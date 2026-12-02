"""SQL Review workflow service (manual Claude handoff; no AI is called).

prepare (real metadata for every referenced table + static analysis + optional EXPLAIN)
  -> prompt (SQL_REVIEW template, with the app's own findings labelled as such)
  -> user takes it to Claude Enterprise and pastes the reply
  -> validate (handoff contract + review rules: A-H, original unchanged, silent logic changes, execution claims)
  -> verify (compile check, analysis of the corrected SQL, original-vs-corrected RESULT comparison on real data).
Nothing here asks an AI anything. Only approved single read-only SELECTs ever run (SqlDeveloperService enforces it).
"""
from __future__ import annotations

import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal

from copilot.services.audit_service import STATUS_FAILURE, STATUS_SUCCESS, AuditService
from copilot.services.handoff_service import HandoffCenterService
from copilot.services.prompt_builder import HandoffPrompt, MetadataContext, table_meta_from_structure
from copilot.services.response_validator import ValidationReport
from copilot.services.review_validator import ReviewReport, ReviewValidator
from copilot.services.snowflake_service import ExplainResult, SnowflakeServiceError
from copilot.services.sql_analysis import AnalysisReport, SqlAnalyzer
from copilot.services.sql_developer_service import SqlDeveloperService, StructureLoad, TableRef
from copilot.utils.helpers import utc_now_iso

MODULE = "sql_review"
MAX_FINDINGS_IN_PROMPT = 40


@dataclass
class ReviewContext:
    sql: str
    load: StructureLoad
    analysis: AnalysisReport
    explain: ExplainResult | None = None
    referenced: list = field(default_factory=list)       # table references found in the SQL
    prepared_at: str = ""


@dataclass(frozen=True)
class CorrectedAnalysis:
    report: AnalysisReport
    introduced: tuple = ()      # NEW warnings/errors on the corrected SQL (possible regressions)
    resolved: tuple = ()        # findings on the original that the corrected SQL no longer has
    new_notes: tuple = ()       # NEW info-level notes (for example about an explicit join); not regressions


@dataclass(frozen=True)
class ResultComparison:
    rows_original: int
    rows_corrected: int
    columns_original: tuple
    columns_corrected: tuple
    identical: bool | None            # None = inconclusive
    inconclusive_reason: str = ""
    same_order: bool | None = None
    only_in_original: tuple = ()      # sample rows
    only_in_corrected: tuple = ()
    columns_match: bool = True


def _cell(v):
    if isinstance(v, Decimal):
        return round(float(v), 9)
    if isinstance(v, float):
        return round(v, 9)
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    return v


def _norm_rows(rows) -> list:
    return [tuple(_cell(c) for c in r) for r in rows]


class SqlReviewService:
    def __init__(self, sqldev: SqlDeveloperService, handoff: HandoffCenterService, audit: AuditService,
                 validator: ReviewValidator | None = None):
        self._sd, self._hc, self._audit = sqldev, handoff, audit
        self._validator = validator or ReviewValidator()

    @property
    def sqldev(self) -> SqlDeveloperService:
        return self._sd

    def _rec(self, op: str, status: str, start: float, category: str = "none") -> None:
        self._audit.record(MODULE, op, status, (time.perf_counter() - start) * 1000, category)

    # ---------------------------------------------------------------- prepare
    def prepare(self, sql: str, default_database: str, default_schema: str, run_explain: bool = False) -> ReviewContext:
        """Read the real structure of every table the SQL references, then analyse the SQL against it."""
        start = time.perf_counter()
        first = SqlAnalyzer(()).analyze(sql)                 # no metadata yet: just discover table references
        refs, seen = [], set()
        for st in first.statements:
            if st.kind in ("CREATE", "DROP", "ALTER", "TRUNCATE"):
                continue
            for ref in st.tables:
                parts = ref.split(".")
                key = (parts[-3] if len(parts) >= 3 else default_database, parts[-2] if len(parts) >= 2 else default_schema,
                       parts[-1])
                if key[0] and key[1] and tuple(k.upper() for k in key) not in seen:
                    seen.add(tuple(k.upper() for k in key))
                    refs.append(TableRef(*key))
        load = StructureLoad(loaded_at=utc_now_iso())
        if refs:
            for ref, res in zip(refs, self._sd._meta.table_structures([r.as_tuple() for r in refs])):
                if res.structure is not None:
                    load.extra.append(res.structure)
                else:
                    load.extra_errors.append((f"{ref.database}.{ref.schema}.{ref.table}".upper(),
                                              res.error_category, res.error_message))
        bad = bool(load.extra_errors)
        self._rec("review_prepare", STATUS_FAILURE if bad else STATUS_SUCCESS, start,
                  load.extra_errors[0][1] if bad else "none")
        analysis = self._sd.analyze(sql, load)
        explain = None
        if run_explain and analysis.statements and analysis.statements[0].executable:
            try:
                explain = self._sd.explain(sql)
            except SnowflakeServiceError as exc:
                explain = ExplainResult(False, "", exc.error_category, exc.message)
        return ReviewContext(sql, load, analysis, explain, [f"{r.schema}.{r.table}".upper() for r in refs], utc_now_iso())

    def tool_findings_text(self, ctx: ReviewContext) -> str:
        """Plain-text findings for the prompt. Deterministic, clearly NOT AI output and NOT Snowflake validation."""
        lines = [f"Computed by this application at {ctx.prepared_at} UTC. These are deterministic static checks (SQL "
                 "parser plus table metadata). They are not AI output and not validation by Snowflake."]
        loaded = [s.qualified for s in ctx.load.extra]
        lines.append("Metadata loaded for: " + (", ".join(loaded) if loaded else "none"))
        for name, cat, msg in ctx.load.extra_errors:
            lines.append(f"Metadata NOT loaded for {name} ({cat}); checks involving it were skipped.")
        shown = [f for f in ctx.analysis.findings if not (f.check == "classification" and f.level == "info")]
        lines.append(f"Static analysis findings: {len(shown)}" + (" (first %d shown)" % MAX_FINDINGS_IN_PROMPT
                                                                  if len(shown) > MAX_FINDINGS_IN_PROMPT else ""))
        for f in shown[:MAX_FINDINGS_IN_PROMPT]:
            lines.append(f"- [{f.level}] {f.check}: {f.message}")
        if ctx.explain is None:
            lines.append("Snowflake compile check (EXPLAIN): not run.")
        elif ctx.explain.ok:
            lines.append("Snowflake compile check (EXPLAIN): Snowflake compiled the query successfully. The query "
                         "was not executed and no result rows were produced.")
        else:
            lines.append(f"Snowflake compile check (EXPLAIN): REJECTED ({ctx.explain.error_category}): {ctx.explain.message}")
        return "\n".join(lines)

    # ------------------------------------------------------------------ prompt
    def metadata_context(self, ctx: ReviewContext) -> MetadataContext:
        return MetadataContext(source=tuple(table_meta_from_structure(s) for s in ctx.load.extra),
                               origin="snowflake_information_schema" if ctx.load.extra else "none",
                               retrieved_at=ctx.load.loaded_at)

    def create_prompt(self, ctx: ReviewContext, business_intent: str = "", evidence: str = "",
                      tool_findings: str | None = None) -> HandoffPrompt:
        start = time.perf_counter()
        inputs = {"sql": ctx.sql, "business_intent": business_intent, "evidence": evidence,
                  "tool_findings": self.tool_findings_text(ctx) if tool_findings is None else tool_findings}
        try:
            prompt = self._hc.create_prompt("SQL_REVIEW", inputs, self.metadata_context(ctx))
        except Exception as exc:
            self._rec("review_prompt", "REJECTED", start, getattr(exc, "error_category", "input"))
            raise
        self._rec("review_prompt", STATUS_SUCCESS, start)
        return prompt

    # --------------------------------------------------------------- response
    def review_response(self, prompt: HandoffPrompt, original_sql: str, text: str, origin_confirmed: bool = False
                        ) -> ReviewReport:
        start = time.perf_counter()
        base: ValidationReport = self._hc.submit_and_validate(prompt, text, origin_confirmed)
        report = self._validator.review(prompt, original_sql, text, base)
        bad = report.status in ("INVALID", "MISSING")
        self._rec("review_validation", STATUS_FAILURE if bad else STATUS_SUCCESS, start, "response_format" if bad else "none")
        return report

    def analyze_corrected(self, ctx: ReviewContext, report: ReviewReport) -> CorrectedAnalysis | None:
        if not report.corrected_sql.strip():
            return None
        after = self._sd.analyze(report.corrected_sql, ctx.load)

        def key(f):
            return (f.check, f.message)
        skip = lambda f: f.check == "classification"
        before = {key(f) for f in ctx.analysis.findings if not skip(f)}
        now = {key(f) for f in after.findings if not skip(f)}
        fresh = [f for f in after.findings if not skip(f) and key(f) not in before]
        introduced = tuple(f for f in fresh if f.level in ("error", "warning"))
        new_notes = tuple(f for f in fresh if f.level == "info")
        resolved = tuple(f for f in ctx.analysis.findings if not skip(f) and key(f) not in now)
        return CorrectedAnalysis(after, introduced, resolved, new_notes)

    # --------------------------------------------------- real result comparison
    def compare_results(self, original: str, corrected: str, original_report: AnalysisReport,
                        corrected_report: AnalysisReport, acknowledge_errors: bool = False) -> ResultComparison:
        """Run BOTH queries (each must be an approved single read-only SELECT) and compare the actual result sets.
        Row order is ignored (multiset comparison); truncated results make the comparison inconclusive."""
        start = time.perf_counter()
        try:
            a = self._sd.execute(original, self._sd.approve(original, original_report, acknowledge_errors))
            b = self._sd.execute(corrected, self._sd.approve(corrected, corrected_report, acknowledge_errors))
        except Exception as exc:
            self._rec("results_comparison", STATUS_FAILURE, start, getattr(exc, "error_category", "other"))
            raise
        ra, rb = _norm_rows(a.rows), _norm_rows(b.rows)
        cols_match = [c.upper() for c in a.columns] == [c.upper() for c in b.columns]
        reason = ""
        if a.truncated or b.truncated:
            reason = f"A result was capped at {a.max_rows:,} rows, so the comparison is incomplete."
        elif len(a.columns) != len(b.columns):
            reason = "The queries return a different number of columns."
        ca, cb = Counter(ra), Counter(rb)
        only_a, only_b = tuple((ca - cb).elements()), tuple((cb - ca).elements())
        identical = None if reason else (not only_a and not only_b)
        self._rec("results_comparison", STATUS_SUCCESS, start)
        return ResultComparison(a.row_count, b.row_count, a.columns, b.columns, identical, reason,
                                (ra == rb) if identical else None, only_a[:5], only_b[:5], cols_match)

    # ----------------------------------------------------------------- history
    def history(self, limit: int = 50) -> list:
        return [r for r in reversed(self._audit.read_all()) if r.module == MODULE][:limit]
