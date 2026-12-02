"""SQL Optimizer workflow service (manual Claude handoff; no AI is called).

prepare  : AST structure + real table metadata + static analysis + optional Snowflake EXPLAIN plan
prompt   : optimization prompt = original SQL + AST structure + table metadata + EXPLAIN output + business constraints
reply    : validated (contract, optimized SQL identified, silent logic changes, UNSUPPORTED PERFORMANCE NUMBERS)
compare  : original vs optimized: structure metrics, filters, joins, aggregations, static findings, plan estimates
measure  : run both (approved read-only SELECTs, result cache OFF), read REAL figures from query history
Nothing is fabricated: figures come from Snowflake or are absent. A simpler query is not necessarily faster.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field

from copilot.services.audit_service import STATUS_FAILURE, STATUS_SUCCESS, AuditService
from copilot.services.handoff_service import HandoffCenterService
from copilot.services.optimizer_validator import OptimizationReply, OptimizerReplyValidator
from copilot.services.prompt_builder import HandoffPrompt
from copilot.services.query_history_service import QueryHistoryService, QueryProfile, summarize
from copilot.services.snowflake_service import ExplainPlan, SnowflakeServiceError
from copilot.services.sql_analysis import AnalysisReport
from copilot.services.sql_developer_service import SqlDeveloperService
from copilot.services.sql_logic_diff import LogicChange, LogicDiff, compare_logic
from copilot.services.sql_review_service import ReviewContext, SqlReviewService
from copilot.services.sql_structure import (
    FormattedSql, StructureReport, analyze_structure, format_sql, structure_text,
)
from copilot.utils.helpers import utc_now_iso

MODULE = "sql_optimizer"
MAX_RUNS = 5
METRIC_ROWS = ("tables", "joins", "cartesian_joins", "subqueries", "max_subquery_depth", "correlated_subqueries", "ctes",
               "window_functions", "aggregates", "select_star", "repeated_expressions", "predicates", "nodes")
GROUPS = {"Filters": ("filter",), "Joins": ("tables", "join kind", "join condition"),
          "Aggregations": ("aggregation", "grouping", "having"), "Windows": ("window", "qualify"),
          "Projections": ("projection", "distinct"), "Result shaping": ("limit", "set operation"),
          "Ordering": ("ordering",)}


@dataclass
class OptimizationContext:
    sql: str
    structure: StructureReport
    formatted: FormattedSql
    review: ReviewContext                      # real table metadata + static analysis of the original
    plan: ExplainPlan | None = None            # EXPLAIN of the original (compile-time estimates), if requested
    prepared_at: str = ""


@dataclass(frozen=True)
class MetricRow:
    name: str
    before: float
    after: float

    @property
    def delta(self) -> float:
        return round(self.after - self.before, 1)


@dataclass
class OptimizationComparison:
    optimized_sql: str
    before: StructureReport
    after: StructureReport
    logic: LogicDiff
    metrics: tuple = ()
    groups: dict = field(default_factory=dict)             # group name -> [LogicChange]
    analysis_after: AnalysisReport | None = None
    introduced: tuple = ()                                  # NEW static warnings/errors on the optimized SQL
    resolved: tuple = ()                                    # static findings the optimized SQL no longer has
    structural_introduced: tuple = ()
    structural_resolved: tuple = ()
    plan_after: ExplainPlan | None = None
    plan_delta: dict = field(default_factory=dict)          # EXPLAIN estimates: key -> (before, after); NOT measured


@dataclass(frozen=True)
class RunRecord:
    label: str                 # original | optimized
    run: int
    query_id: str
    rows: int
    client_ms: float           # wall clock seen by this application (includes network); NOT Snowflake's figure


@dataclass
class Measurement:
    runs: int
    records: tuple
    profiles: dict = field(default_factory=dict)            # query_id -> QueryProfile (REAL, from query history)
    missing: tuple = ()
    history_ok: bool = True
    history_message: str = ""
    summary: dict = field(default_factory=dict)             # label -> {metric: MetricSummary}
    notes: tuple = ()
    verdict: str = ""

    def profiles_for(self, label: str) -> list:
        ids = [r.query_id for r in self.records if r.label == label]
        return [self.profiles[i] for i in ids if i in self.profiles]


def _key(f):
    return (f.check, f.message)


class SqlOptimizerService:
    def __init__(self, review: SqlReviewService, history: QueryHistoryService, sqldev: SqlDeveloperService,
                 handoff: HandoffCenterService, audit: AuditService, validator: OptimizerReplyValidator | None = None):
        self._review, self._history, self._sd, self._hc, self._audit = review, history, sqldev, handoff, audit
        self._validator = validator or OptimizerReplyValidator()

    def _rec(self, op, status, start, category="none"):
        self._audit.record(MODULE, op, status, (time.perf_counter() - start) * 1000, category)

    @property
    def history(self) -> QueryHistoryService:
        return self._history

    # ----------------------------------------------------------------- prepare
    def prepare(self, sql: str, default_database: str, default_schema: str, run_explain: bool = False) -> OptimizationContext:
        start = time.perf_counter()
        structure, formatted = analyze_structure(sql), format_sql(sql)
        rctx = self._review.prepare(sql, default_database, default_schema, run_explain=False)
        plan = None
        if run_explain and rctx.analysis.statements and rctx.analysis.statements[0].executable:
            try:
                plan = self._sd.snowflake.explain_plan(sql)
            except SnowflakeServiceError as exc:
                plan = ExplainPlan(False, error_category=exc.error_category, message=exc.message)
        failed = (plan is not None and not plan.ok) or bool(rctx.load.extra_errors)
        self._rec("optimizer_prepare", STATUS_FAILURE if failed else STATUS_SUCCESS, start,
                  (plan.error_category if plan is not None and not plan.ok else
                   rctx.load.extra_errors[0][1] if rctx.load.extra_errors else "none"))
        return OptimizationContext(sql, structure, formatted, rctx, plan, utc_now_iso())

    def explain(self, ctx: OptimizationContext) -> ExplainPlan:
        """(Re)run EXPLAIN for the original. Compiles only."""
        start = time.perf_counter()
        ctx.plan = self._sd.snowflake.explain_plan(ctx.sql)
        self._rec("optimizer_explain", STATUS_SUCCESS if ctx.plan.ok else STATUS_FAILURE, start,
                  "none" if ctx.plan.ok else ctx.plan.error_category)
        return ctx.plan

    # ------------------------------------------------------------------ prompt
    def create_prompt(self, ctx: OptimizationContext, goal: str, business_constraints: str = "", symptoms: str = "",
                      measured_evidence: str = "") -> HandoffPrompt:
        start = time.perf_counter()
        inputs = {"requirement": goal, "sql": ctx.sql, "business_constraints": business_constraints,
                  "structure": structure_text(ctx.structure),
                  "explain_output": ("Snowflake EXPLAIN (compile-time plan; the query was not run):\n" + ctx.plan.text)
                  if ctx.plan is not None and ctx.plan.ok else "",
                  "measured_evidence": measured_evidence, "symptoms": symptoms}
        try:
            prompt = self._hc.create_prompt("SQL_OPTIMIZATION", inputs, self._review.metadata_context(ctx.review))
        except Exception as exc:
            self._rec("optimizer_prompt", "REJECTED", start, getattr(exc, "error_category", "input"))
            raise
        self._rec("optimizer_prompt", STATUS_SUCCESS, start)
        return prompt

    # ------------------------------------------------------------------- reply
    def check_reply(self, prompt: HandoffPrompt, ctx: OptimizationContext, text: str, origin_confirmed: bool = False
                    ) -> OptimizationReply:
        start = time.perf_counter()
        base = self._hc.submit_and_validate(prompt, text, origin_confirmed)
        reply = self._validator.check(prompt, ctx.sql, text, base)
        bad = reply.status in ("INVALID", "MISSING")
        self._rec("optimizer_reply", STATUS_FAILURE if bad else STATUS_SUCCESS, start, "response_format" if bad else "none")
        return reply

    # ----------------------------------------------------------------- compare
    def compare(self, ctx: OptimizationContext, optimized_sql: str, run_plan: bool = False) -> OptimizationComparison:
        start = time.perf_counter()
        after = analyze_structure(optimized_sql)
        logic = compare_logic(ctx.sql, optimized_sql)
        metrics = tuple(MetricRow(k, ctx.structure.metrics.get(k, 0), after.metrics.get(k, 0)) for k in METRIC_ROWS
                        if ctx.structure.parse_ok and after.parse_ok) + (
            (MetricRow("complexity index (not a runtime prediction)", ctx.structure.complexity_score, after.complexity_score),)
            if ctx.structure.parse_ok and after.parse_ok else ())
        groups = {name: [c for c in logic.changes if c.area in areas] for name, areas in GROUPS.items()} if logic.comparable else {}
        groups = {k: v for k, v in groups.items() if v}
        analysis_after = self._sd.analyze(optimized_sql, ctx.review.load)
        skip = lambda f: f.check == "classification"
        before_keys = {_key(f) for f in ctx.review.analysis.findings if not skip(f)}
        after_keys = {_key(f) for f in analysis_after.findings if not skip(f)}
        introduced = tuple(f for f in analysis_after.findings if not skip(f) and _key(f) not in before_keys
                           and f.level in ("error", "warning"))
        resolved = tuple(f for f in ctx.review.analysis.findings if not skip(f) and _key(f) not in after_keys)
        s_before = {(f.check, f.message) for f in ctx.structure.findings}
        s_after = {(f.check, f.message) for f in after.findings}
        s_intro = tuple(f for f in after.findings if (f.check, f.message) not in s_before and f.level in ("error", "warning"))
        s_res = tuple(f for f in ctx.structure.findings if (f.check, f.message) not in s_after)
        plan_after, delta = None, {}
        if run_plan and analysis_after.statements and analysis_after.statements[0].executable:
            try:
                plan_after = self._sd.snowflake.explain_plan(optimized_sql)
            except SnowflakeServiceError as exc:
                plan_after = ExplainPlan(False, error_category=exc.error_category, message=exc.message)
            if plan_after.ok and ctx.plan is not None and ctx.plan.ok:
                delta = {k: (ctx.plan.global_stats.get(k), plan_after.global_stats.get(k))
                         for k in ("partitionsTotal", "partitionsAssigned", "bytesAssigned")}
        self._rec("optimizer_compare", STATUS_SUCCESS, start)
        return OptimizationComparison(optimized_sql, ctx.structure, after, logic, metrics, groups, analysis_after, introduced,
                                      resolved, s_intro, s_res, plan_after, delta)

    # ----------------------------------------------------------------- measure
    def measure(self, ctx: OptimizationContext, optimized_sql: str, original_report: AnalysisReport,
                optimized_report: AnalysisReport, runs: int = 3, acknowledge_errors: bool = False) -> Measurement:
        """Run both queries ``runs`` times each (alternating order, result cache OFF), then read the REAL figures Snowflake
        recorded in query history. Both must be single read-only SELECTs that the caller approved."""
        start = time.perf_counter()
        runs = max(1, min(int(runs), MAX_RUNS))
        queries = {"original": (ctx.sql, original_report), "optimized": (optimized_sql, optimized_report)}
        approvals = {k: self._sd.approve(sql, rep, acknowledge_errors) for k, (sql, rep) in queries.items()}
        records = []
        try:
            for i in range(runs):
                order = ("original", "optimized") if i % 2 == 0 else ("optimized", "original")
                for label in order:
                    res = self._sd.execute(queries[label][0], approvals[label], use_cached_result=False,
                                           query_tag_suffix=f"benchmark:{label}")
                    records.append(RunRecord(label, i + 1, res.query_id, res.row_count, round(res.duration_ms, 1)))
        except Exception as exc:
            self._rec("optimizer_measure", STATUS_FAILURE, start, getattr(exc, "error_category", "other"))
            raise
        ids = [r.query_id for r in records]
        hist = self._history.profiles(ids)
        m = Measurement(runs, tuple(records), hist.profiles, hist.missing, hist.ok, hist.message)
        self._summarise(m)
        self._rec("optimizer_measure", STATUS_SUCCESS, start)
        return m

    @staticmethod
    def _summarise(m: Measurement) -> None:
        notes = ["The result cache was disabled for these runs. Snowflake's warehouse (disk) cache still applies, so "
                 "later runs can be faster than the first."]
        if not m.history_ok:
            m.notes = tuple(notes + [f"Query history could not be read ({m.history_message}); no execution figures are "
                                     "available, so no performance statement is made."])
            m.verdict = "No performance conclusion: execution figures were not available."
            return
        for label in ("original", "optimized"):
            ps = m.profiles_for(label)
            m.summary[label] = {
                "elapsed_ms": summarize(p.total_elapsed_ms for p in ps), "compilation_ms": summarize(p.compilation_ms for p in ps),
                "execution_ms": summarize(p.execution_ms for p in ps), "queued_ms": summarize(p.queued_ms for p in ps),
                "bytes_scanned": summarize(p.bytes_scanned for p in ps), "rows_produced": summarize(p.rows_produced for p in ps)}
        total = len(m.records)
        if m.missing:
            notes.append(f"Query history returned {total - len(m.missing)} of {total} runs; the figures use the runs it returned.")
        if any(p.possibly_cached for p in m.profiles.values()):
            notes.append("Some runs show 0 bytes scanned with near-zero execution time, which looks like a cache hit despite "
                         "disabling the result cache; treat those figures with caution.")
        if any(p.status != "SUCCESS" for p in m.profiles.values()):
            notes.append("Some runs did not finish with status SUCCESS; see the per-run table.")
        rows = {r.label: {x.rows for x in m.records if x.label == r.label} for r in m.records}
        if rows.get("original") != rows.get("optimized"):
            notes.append("The two queries returned different row counts: their results are NOT the same.")
        a, b = m.summary["original"]["elapsed_ms"], m.summary["optimized"]["elapsed_ms"]
        if m.runs < 3:
            notes.append(f"Only {m.runs} run(s) per query: treat the figures as indicative, not conclusive.")
        if a.n == 0 or b.n == 0 or not a.median:
            m.verdict = "No performance conclusion: elapsed time was not reported for both queries."
        else:
            diff = (b.median - a.median) / a.median * 100
            overlap = not (b.maximum < a.minimum or a.maximum < b.minimum)
            if max(a.median, b.median) < 200:
                notes.append("Both queries finish in well under a second; differences of tens of milliseconds are within "
                             "normal run-to-run variation, especially on small data.")
            m.verdict = (f"MEASURED median total elapsed time: original {a.median:.0f} ms, optimized {b.median:.0f} ms "
                         f"({diff:+.0f}% relative to the original) over {m.runs} run(s) each. "
                         + ("The ranges overlap, so the difference may be noise. " if overlap else "The ranges do not overlap. ")
                         + "This is a measurement of these runs on this warehouse at this time, not a guarantee.")
        m.notes = tuple(notes)
