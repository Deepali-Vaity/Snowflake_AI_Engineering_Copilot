"""SQL Optimizer workflow: prepare -> prompt -> reply -> compare -> measure. Fake Snowflake only."""
import pytest

from config.settings import PROJECT_ROOT, load_settings
from copilot.services.artifact_service import ArtifactService
from copilot.services.audit_service import LOG_FILENAME, AuditService
from copilot.services.handoff_service import HandoffCenterService
from copilot.services.metadata_service import MetadataService
from copilot.services.prompt_builder import PromptBuilder
from copilot.services.prompt_service import PromptService
from copilot.services.query_history_service import QueryHistoryService
from copilot.services.response_validator import ResponseValidator
from copilot.services.snowflake_service import QUERY_TAG, SnowflakeService
from copilot.services.sql_developer_service import ExecutionRefused, SqlDeveloperService
from copilot.services.sql_optimizer_service import MAX_RUNS, SqlOptimizerService
from copilot.services.sql_review_service import SqlReviewService
from tests.fake_snowflake import DEFAULT_PLAN, FakeConn
from tests.optimizer_fixtures import EVIDENCE, OPT_ORIGINAL, OPT_REWRITE, OPT_STYLE_ONLY, optimization_reply
from tests.structures import all_structures

ENV = {"SNOWFLAKE_ACCOUNT": "a", "SNOWFLAKE_USER": "u", "SNOWFLAKE_PASSWORD": "pw", "SNOWFLAKE_ROLE": "R"}
DB, SCH = "COPILOT_SAMPLE_DB", "RAW"


def build(tmp_path, **conn_kw):
    conn = FakeConn(all_structures(), **conn_kw)
    kwargs_seen = []

    def connect_fn(**kw):
        kwargs_seen.append(kw)
        return conn

    sf = SnowflakeService(load_settings(env=ENV, load_dotenv_file=False), connect_fn=connect_fn)
    audit = AuditService(tmp_path / "audit")
    hc = HandoffCenterService(PromptBuilder(PromptService(PROJECT_ROOT / "prompts")), ResponseValidator(),
                              ArtifactService(tmp_path / "out"), audit)
    sd = SqlDeveloperService(MetadataService(sf), sf, hc, audit)
    review = SqlReviewService(sd, hc, audit)
    opt = SqlOptimizerService(review, QueryHistoryService(sf), sd, hc, audit)
    return opt, conn, audit, kwargs_seen


def ops(audit):
    return [(r.operation_type, r.status, r.error_category) for r in audit.read_all() if r.module == "sql_optimizer"]


# ------------------------------------------------------------------- prepare
def test_prepare_collects_structure_formatting_metadata_and_static_analysis(tmp_path):
    opt, _, audit, _ = build(tmp_path)
    ctx = opt.prepare(OPT_ORIGINAL, DB, SCH)
    assert ctx.structure.parse_ok and ctx.structure.metrics["joins"] == 1 and "non_sargable_predicate" in {f.check for f in ctx.structure.findings}
    assert ctx.formatted.ok and ctx.formatted.verified is True
    assert sorted(s.name for s in ctx.review.load.extra) == ["CUSTOMER", "CUSTOMER_ALERT"] and ctx.plan is None
    assert ("optimizer_prepare", "SUCCESS", "none") in ops(audit)


def test_prepare_with_explain_attaches_snowflakes_plan_untouched(tmp_path):
    opt, conn, _, _ = build(tmp_path)
    ctx = opt.prepare(OPT_ORIGINAL, DB, SCH, run_explain=True)
    assert ctx.plan.ok and ctx.plan.global_stats == {"partitionsTotal": 2, "partitionsAssigned": 2, "bytesAssigned": 463872}
    assert sum(1 for s in conn.statements if s.startswith("EXPLAIN USING TABULAR")) == 1


def test_explain_is_skipped_for_non_select_and_failures_are_exact(tmp_path):
    opt, conn, audit, _ = build(tmp_path)
    ctx = opt.prepare("DELETE FROM RAW.CUSTOMER_ALERT WHERE ALERT_ID = 1", DB, SCH, run_explain=True)
    assert ctx.plan is None and not any(s.startswith("EXPLAIN") for s in conn.statements)

    class ProgrammingError(Exception):
        errno, msg = 904, "SQL compilation error: invalid identifier 'X'"

    opt2, _, audit2, _ = build(tmp_path / "b", fail_on={"EXPLAIN": ProgrammingError()})
    ctx2 = opt2.prepare(OPT_ORIGINAL, DB, SCH, run_explain=True)
    assert not ctx2.plan.ok and "invalid identifier 'X'" in ctx2.plan.message
    assert ("optimizer_prepare", "FAILURE", "query") in ops(audit2)


# ------------------------------------------------------------------- prompt
def test_prompt_contains_the_five_required_parts(tmp_path):
    opt, _, audit, _ = build(tmp_path)
    ctx = opt.prepare(OPT_ORIGINAL, DB, SCH, run_explain=True)
    p = opt.create_prompt(ctx, "Reduce data scanned", "Output columns must stay REGION and ALERTS", "Slow on the full table")
    t = p.text
    assert OPT_ORIGINAL in t                                                              # 1. original SQL
    assert "AST-derived structure" in t and "non_sargable_predicate" in t and "Joins (1)" in t      # 2. AST-derived structure
    assert f"### {DB}.RAW.CUSTOMER_ALERT" in t and "| ALERT_ID | NUMBER(12,0) | NO |" in t        # 3. table metadata
    assert "Snowflake EXPLAIN (compile-time plan; the query was not run)" in t and "partitionsAssigned=2" in t   # 4. EXPLAIN
    assert "Output columns must stay REGION and ALERTS" in t                              # 5. business constraints
    assert set(p.supplied_inputs) == {"requirement", "sql", "business_constraints", "structure", "explain_output", "symptoms"}
    assert p.workflow_key == "SQL_OPTIMIZATION" and ("optimizer_prompt", "SUCCESS", "none") in ops(audit)


def test_prompt_without_explain_has_no_explain_section_and_does_not_invent_one(tmp_path):
    opt, _, _, _ = build(tmp_path)
    p = opt.create_prompt(opt.prepare(OPT_ORIGINAL, DB, SCH), "goal")
    assert "explain_output" not in p.supplied_inputs and "Snowflake EXPLAIN output" not in p.text
    assert "measured_evidence" not in p.supplied_inputs


def test_prompt_states_the_no_fabrication_rules(tmp_path):
    opt, _, _, _ = build(tmp_path)
    t = opt.create_prompt(opt.prepare(OPT_ORIGINAL, DB, SCH), "goal").text
    assert "Do not fabricate performance numbers" in t and "A structurally simpler query is not necessarily faster" in t
    assert "Preserve business logic exactly" in t and "You cannot run SQL" in t


def test_credentials_in_constraints_are_blocked(tmp_path):
    opt, _, _, _ = build(tmp_path)
    with pytest.raises(Exception):
        opt.create_prompt(opt.prepare(OPT_ORIGINAL, DB, SCH), "goal", "connect with password=Hunter2!")


# ------------------------------------------------------------------- reply
def test_check_reply_combines_contract_and_optimizer_rules(tmp_path):
    opt, _, audit, _ = build(tmp_path)
    ctx = opt.prepare(OPT_ORIGINAL, DB, SCH)
    p = opt.create_prompt(ctx, "goal")
    # the service builds its own prompt id; rebuild the reply for THIS prompt
    reply = opt.check_reply(p, ctx, optimization_reply(p), origin_confirmed=True)
    assert reply.status == "VALID" and reply.optimized_sql.strip() == OPT_REWRITE and reply.base.handoff_id == p.handoff_id
    assert ("optimizer_reply", "SUCCESS", "none") in ops(audit)
    bad = opt.check_reply(p, ctx, optimization_reply(p, summary_extra=" It is 10x faster."), True)
    assert "unsupported_performance_claim" in {i.code for i in bad.warnings}


# ------------------------------------------------------------------ compare
def test_compare_reports_changed_filters_joins_aggregations_and_structure(tmp_path):
    opt, _, audit, _ = build(tmp_path)
    ctx = opt.prepare(OPT_ORIGINAL, DB, SCH)
    c = opt.compare(ctx, OPT_REWRITE)
    assert c.logic.comparable and set(c.groups) == {"Filters"}                     # comma->JOIN is not a logic change
    texts = [x.text for x in c.groups["Filters"]]
    assert any("TO_CHAR" in t and t.startswith("filter: removed") for t in texts) and any("ALERT_TS" in t and "added" in t for t in texts)
    m = {r.name: r for r in c.metrics}
    assert m["predicates"].before != m["predicates"].after or m["nodes"].before != m["nodes"].after
    assert any(f.check == "non_sargable_predicate" for f in c.structural_resolved) and c.structural_introduced == ()
    assert ("optimizer_compare", "SUCCESS", "none") in ops(audit)


def test_compare_detects_join_and_aggregation_changes(tmp_path):
    opt, _, _, _ = build(tmp_path)
    ctx = opt.prepare(OPT_ORIGINAL, DB, SCH)
    left = OPT_ORIGINAL.replace("FROM RAW.CUSTOMER_ALERT a, RAW.CUSTOMER c\nWHERE a.CUSTOMER_ID = c.CUSTOMER_ID\n  AND",
                                "FROM RAW.CUSTOMER_ALERT a LEFT JOIN RAW.CUSTOMER c ON a.CUSTOMER_ID = c.CUSTOMER_ID\nWHERE")
    c = opt.compare(ctx, left)
    assert "Joins" in c.groups and any(x.area == "join kind" for x in c.groups["Joins"])
    agg = opt.compare(ctx, OPT_ORIGINAL.replace("COUNT(*) AS alerts", "COUNT(DISTINCT a.CUSTOMER_ID) AS alerts"))
    assert "Aggregations" in agg.groups and any(x.area == "aggregation" for x in agg.groups["Aggregations"])


def test_style_only_change_has_no_changed_groups(tmp_path):
    opt, _, _, _ = build(tmp_path)
    ctx = opt.prepare(OPT_ORIGINAL, DB, SCH)
    assert opt.compare(ctx, OPT_STYLE_ONLY).groups == {} and opt.compare(ctx, OPT_STYLE_ONLY).logic.result_affecting == []


def test_compare_flags_new_static_problems_introduced_by_the_rewrite(tmp_path):
    opt, _, _, _ = build(tmp_path)
    ctx = opt.prepare(OPT_ORIGINAL, DB, SCH)
    c = opt.compare(ctx, OPT_REWRITE.replace("c.REGION", "c.REGIONN", 1))
    assert any(f.check == "missing_column" and "REGIONN" in f.message for f in c.introduced)


def test_plan_estimates_are_compared_only_when_both_plans_exist_and_are_snowflakes_numbers(tmp_path):
    after_plan = [{"operation": "GlobalStats", "partitionsTotal": 2, "partitionsAssigned": 1, "bytesAssigned": 200000}]
    opt, _, _, _ = build(tmp_path, plans={"ALERT_TS >= ": after_plan})
    ctx = opt.prepare(OPT_ORIGINAL, DB, SCH, run_explain=True)
    c = opt.compare(ctx, OPT_REWRITE, run_plan=True)
    assert c.plan_delta == {"partitionsTotal": (2, 2), "partitionsAssigned": (2, 1), "bytesAssigned": (463872, 200000)}
    no_before = opt.compare(opt.prepare(OPT_ORIGINAL, DB, SCH), OPT_REWRITE, run_plan=True)      # original has no plan
    assert no_before.plan_delta == {} and no_before.plan_after.ok
    assert opt.compare(ctx, OPT_REWRITE).plan_after is None


# ------------------------------------------------------------------ measure
def hist(elapsed_by_label):
    """History fake: figures depend on which query the id belongs to (via the SQL the fake recorded)."""
    holder = {}

    def fn(qid):
        sql = holder["conn"].qids[qid]
        label = "original" if "TO_CHAR" in sql else "optimized"
        vals = elapsed_by_label[label]
        i = sum(1 for q, s in holder["conn"].qids.items() if q <= qid and (("TO_CHAR" in s) == (label == "original"))) - 1
        e = vals[i % len(vals)]
        return {"TOTAL_ELAPSED_TIME": e, "COMPILATION_TIME": 50, "EXECUTION_TIME": e - 50, "BYTES_SCANNED": 463872 if label == "original" else 200000,
                "ROWS_PRODUCED": 3, "WAREHOUSE_NAME": "AI_WH", "QUERY_TAG": QUERY_TAG + ":benchmark"}
    return fn, holder


def run_measure(tmp_path, original_ms, optimized_ms, runs=3, **kw):
    fn, holder = hist({"original": original_ms, "optimized": optimized_ms})
    opt, conn, audit, seen = build(tmp_path, history=fn, result_columns=("REGION", "ALERTS"), result_rows=(("EMEA", 5),), **kw)
    holder["conn"] = conn
    ctx = opt.prepare(OPT_ORIGINAL, DB, SCH)
    rep_o = opt._sd.analyze(OPT_ORIGINAL, ctx.review.load)
    rep_n = opt._sd.analyze(OPT_REWRITE, ctx.review.load)
    return opt, conn, audit, seen, ctx, opt.measure(ctx, OPT_REWRITE, rep_o, rep_n, runs=runs, acknowledge_errors=True)


def test_measurement_reports_real_history_figures_and_a_labelled_verdict(tmp_path):
    opt, conn, audit, seen, ctx, m = run_measure(tmp_path, [1000, 1200, 1100], [600, 640, 620], runs=3)
    assert len(m.records) == 6 and m.history_ok and m.missing == ()
    assert m.summary["original"]["elapsed_ms"].median == 1100 and m.summary["optimized"]["elapsed_ms"].median == 620
    assert m.summary["original"]["bytes_scanned"].median == 463872 and m.summary["optimized"]["bytes_scanned"].median == 200000
    assert "MEASURED median total elapsed time: original 1100 ms, optimized 620 ms (-44% relative to the original)" in m.verdict
    assert "ranges do not overlap" in m.verdict and "not a guarantee" in m.verdict
    assert ("optimizer_measure", "SUCCESS", "none") in ops(audit)


def test_overlapping_ranges_are_called_possible_noise(tmp_path):
    *_, m = run_measure(tmp_path, [1000, 1200, 1100], [1050, 1150, 1250])
    assert "ranges overlap, so the difference may be noise" in m.verdict


def test_runs_alternate_order_disable_the_result_cache_and_tag_the_queries(tmp_path):
    opt, conn, _, seen, ctx, m = run_measure(tmp_path, [1000], [900], runs=2)
    labels = [r.label for r in m.records]
    assert labels == ["original", "optimized", "optimized", "original"]                   # order alternates to cancel bias
    bench = [k["session_parameters"] for k in seen if "USE_CACHED_RESULT" in k["session_parameters"]]
    assert len(bench) == 4 and all(sp["USE_CACHED_RESULT"] is False for sp in bench)
    assert {sp["QUERY_TAG"] for sp in bench} == {f"{QUERY_TAG}:benchmark:original", f"{QUERY_TAG}:benchmark:optimized"}


def test_runs_are_clamped_and_few_runs_are_called_indicative(tmp_path):
    *_, m = run_measure(tmp_path, [1000], [900], runs=99)
    assert m.runs == MAX_RUNS == 5 and len(m.records) == 10
    *_, one = run_measure(tmp_path / "x", [1000], [900], runs=1)
    assert any("Only 1 run(s) per query" in n for n in one.notes)


def test_very_fast_queries_are_flagged_as_noise_dominated(tmp_path):
    *_, m = run_measure(tmp_path, [40, 44, 42], [30, 35, 33])
    assert any("well under a second" in n for n in m.notes)


def test_cache_hit_signature_and_different_row_counts_are_called_out(tmp_path):
    fn = lambda qid: {"TOTAL_ELAPSED_TIME": 44, "COMPILATION_TIME": 43, "EXECUTION_TIME": 1, "BYTES_SCANNED": 0, "ROWS_PRODUCED": 3}
    opt, conn, _, _ = build(tmp_path, history=fn, result_columns=("R",), result_rows=(("a",),))
    ctx = opt.prepare(OPT_ORIGINAL, DB, SCH)
    m = opt.measure(ctx, OPT_REWRITE, opt._sd.analyze(OPT_ORIGINAL, ctx.review.load), opt._sd.analyze(OPT_REWRITE, ctx.review.load), 1, True)
    assert any("looks like a cache hit" in n for n in m.notes)
    conn.results = {"TO_CHAR": (("R",), (("a",), ("b",)))}                                  # original now returns 2 rows, optimized 1
    m2 = opt.measure(ctx, OPT_REWRITE, opt._sd.analyze(OPT_ORIGINAL, ctx.review.load), opt._sd.analyze(OPT_REWRITE, ctx.review.load), 1, True)
    assert any("different row counts" in n for n in m2.notes)


def test_missing_history_rows_are_reported_and_no_numbers_are_invented(tmp_path):
    opt, conn, _, _ = build(tmp_path, history=lambda qid: None)
    ctx = opt.prepare(OPT_ORIGINAL, DB, SCH)
    m = opt.measure(ctx, OPT_REWRITE, opt._sd.analyze(OPT_ORIGINAL, ctx.review.load), opt._sd.analyze(OPT_REWRITE, ctx.review.load), 2, True)
    assert m.profiles == {} and len(m.missing) == 4 and m.summary["original"]["elapsed_ms"].median is None
    assert m.verdict.startswith("No performance conclusion") and "%" not in m.verdict and "ms" not in m.verdict.replace("elapsed", "")


def test_history_access_failure_gives_no_performance_statement_at_all(tmp_path):
    class ProgrammingError(Exception):
        errno, msg = 3001, "Insufficient privileges to operate on query history"

    opt, conn, _, _ = build(tmp_path, history=lambda q: {}, fail_on={"QUERY_HISTORY": ProgrammingError()})
    ctx = opt.prepare(OPT_ORIGINAL, DB, SCH)
    m = opt.measure(ctx, OPT_REWRITE, opt._sd.analyze(OPT_ORIGINAL, ctx.review.load), opt._sd.analyze(OPT_REWRITE, ctx.review.load), 1, True)
    assert not m.history_ok and "Insufficient privileges" in m.history_message and m.verdict.startswith("No performance conclusion")
    assert any("no performance statement is made" in n for n in m.notes)


def test_measurement_refuses_non_select_and_unacknowledged_errors_and_sends_nothing(tmp_path):
    opt, conn, _, _ = build(tmp_path)
    ctx = opt.prepare(OPT_ORIGINAL, DB, SCH)
    rep_o = opt._sd.analyze(OPT_ORIGINAL, ctx.review.load)
    ddl = opt._sd.analyze("DROP TABLE RAW.PRODUCT", ctx.review.load)
    with pytest.raises(ExecutionRefused):
        opt.measure(ctx, "DROP TABLE RAW.PRODUCT", rep_o, ddl, 1, True)
    bad = opt._sd.analyze("SELECT a.NOPE FROM RAW.CUSTOMER_ALERT a WHERE a.ALERT_ID > 1", ctx.review.load)
    with pytest.raises(ExecutionRefused, match="analysis reported"):
        opt.measure(ctx, "SELECT a.NOPE FROM RAW.CUSTOMER_ALERT a WHERE a.ALERT_ID > 1", rep_o, bad, 1, False)
    assert not any(s.startswith(("SELECT c.REGION", "DROP", "SELECT a.NOPE")) for s in conn.statements)


def test_audit_holds_no_sql_names_or_figures(tmp_path):
    opt, conn, audit, _, ctx, m = run_measure(tmp_path, [1000, 1200], [600, 640], runs=2)
    raw = (audit.audit_dir / LOG_FILENAME).read_text(encoding="utf-8")
    for leaked in ("CUSTOMER_ALERT", "TO_CHAR", "REGION", "1000", "463872", "benchmark"):
        assert leaked not in raw


def test_optimizer_has_no_ai_or_network_dependency():
    import inspect
    from copilot.services import sql_optimizer_service
    src = inspect.getsource(sql_optimizer_service)
    for banned in ("anthropic", "import requests", "urllib", "https://", "ACCOUNT_USAGE"):
        assert banned not in src
