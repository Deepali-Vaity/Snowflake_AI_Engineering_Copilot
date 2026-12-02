"""SQL Review workflow: prepare -> prompt -> validate -> verify. Fake Snowflake only."""
from decimal import Decimal

import pytest

from config.settings import PROJECT_ROOT, load_settings
from copilot.services.artifact_service import ArtifactService
from copilot.services.audit_service import LOG_FILENAME, AuditService
from copilot.services.handoff_service import HandoffCenterService
from copilot.services.metadata_service import MetadataService
from copilot.services.prompt_builder import PromptBuilder
from copilot.services.prompt_service import PromptService
from copilot.services.response_validator import ResponseValidator
from copilot.services.snowflake_service import SnowflakeService
from copilot.services.sql_developer_service import ExecutionRefused, SqlDeveloperService
from copilot.services.sql_review_service import SqlReviewService
from tests.fake_snowflake import FakeConn
from tests.review_fixtures import CORRECTED, CORRECTED_STYLE_ONLY, ORIGINAL, review_reply
from tests.structures import all_structures

ENV = {"SNOWFLAKE_ACCOUNT": "a", "SNOWFLAKE_USER": "u", "SNOWFLAKE_PASSWORD": "pw", "SNOWFLAKE_ROLE": "R"}
DB = "COPILOT_SAMPLE_DB"


def build(tmp_path, **conn_kw):
    conn = FakeConn(all_structures(), **conn_kw)
    sf = SnowflakeService(load_settings(env=ENV, load_dotenv_file=False), connect_fn=lambda **kw: conn)
    audit = AuditService(tmp_path / "audit")
    hc = HandoffCenterService(PromptBuilder(PromptService(PROJECT_ROOT / "prompts")), ResponseValidator(),
                              ArtifactService(tmp_path / "out"), audit)
    sd = SqlDeveloperService(MetadataService(sf), sf, hc, audit)
    return SqlReviewService(sd, hc, audit), conn, audit


def ops(audit, module="sql_review"):
    return [(r.operation_type, r.status, r.error_category) for r in audit.read_all() if r.module == module]


# ------------------------------------------------------------------- prepare
def test_prepare_loads_every_referenced_table_over_one_connection(tmp_path):
    conns = []
    fake = FakeConn(all_structures())
    sf = SnowflakeService(load_settings(env=ENV, load_dotenv_file=False), connect_fn=lambda **kw: (conns.append(1), fake)[1])
    audit = AuditService(tmp_path / "a")
    hc = HandoffCenterService(PromptBuilder(PromptService(PROJECT_ROOT / "prompts")), ResponseValidator(),
                              ArtifactService(tmp_path / "o"), audit)
    rev = SqlReviewService(SqlDeveloperService(MetadataService(sf), sf, hc, audit), hc, audit)
    ctx = rev.prepare(ORIGINAL, DB, "RAW")
    assert sorted(ctx.referenced) == ["RAW.CUSTOMER", "RAW.CUSTOMER_ALERT"]
    assert sorted(s.name for s in ctx.load.extra) == ["CUSTOMER", "CUSTOMER_ALERT"] and ctx.load.extra_errors == []
    assert len(conns) == 1                                    # metadata for both tables over a single connection


def test_prepare_runs_the_static_analysis_with_the_loaded_metadata(tmp_path):
    rev, _, audit = build(tmp_path)
    ctx = rev.prepare(ORIGINAL, DB, "RAW")
    checks = {f.check for f in ctx.analysis.findings}
    assert {"null_handling", "join_condition"} <= checks
    assert any("never true" in f.message for f in ctx.analysis.errors)            # = NULL
    assert ctx.explain is None
    assert ("review_prepare", "SUCCESS", "none") in ops(audit)


def test_unknown_table_is_reported_exactly_and_not_invented(tmp_path):
    rev, _, audit = build(tmp_path)
    ctx = rev.prepare("SELECT x.A FROM RAW.GHOST x WHERE x.A = 1", DB, "RAW")
    assert ctx.load.extra == [] and ctx.load.extra_errors and ctx.load.extra_errors[0][1] == "not_found"
    assert "GHOST" in ctx.load.extra_errors[0][2]
    assert ("review_prepare", "FAILURE", "not_found") in ops(audit)
    assert "NOT loaded for COPILOT_SAMPLE_DB.RAW.GHOST".upper() in rev.tool_findings_text(ctx).upper()


def test_explain_is_optional_and_only_for_a_single_select(tmp_path):
    rev, conn, _ = build(tmp_path)
    ctx = rev.prepare("SELECT ALERT_ID FROM RAW.CUSTOMER_ALERT WHERE ALERT_ID > 1", DB, "RAW", run_explain=True)
    assert ctx.explain is not None and ctx.explain.ok and any(s.startswith("EXPLAIN USING TEXT") for s in conn.statements)
    conn.log.clear()
    ddl = rev.prepare("DROP TABLE RAW.PRODUCT", DB, "RAW", run_explain=True)
    assert ddl.explain is None and not any(s.startswith("EXPLAIN") for s in conn.statements)


# ---------------------------------------------------------------- tool findings
def test_tool_findings_are_labelled_as_not_ai_and_not_snowflake_validation(tmp_path):
    rev, _, _ = build(tmp_path)
    text = rev.tool_findings_text(rev.prepare(ORIGINAL, DB, "RAW"))
    assert "not AI output and not validation by Snowflake" in text
    assert "Metadata loaded for:" in text and "[error] null_handling" in text
    assert "Snowflake compile check (EXPLAIN): not run." in text


def test_explain_result_is_described_without_claiming_execution(tmp_path):
    rev, _, _ = build(tmp_path)
    ctx = rev.prepare("SELECT ALERT_ID FROM RAW.CUSTOMER_ALERT WHERE ALERT_ID > 1", DB, "RAW", run_explain=True)
    text = rev.tool_findings_text(ctx)
    assert "compiled the query successfully" in text and "was not executed and no result rows were produced" in text


def test_explain_rejection_is_quoted_exactly(tmp_path):
    class ProgrammingError(Exception):
        errno, msg = 904, "SQL compilation error: invalid identifier 'NOPE'"

    rev, _, _ = build(tmp_path, fail_on={"EXPLAIN": ProgrammingError()})
    ctx = rev.prepare("SELECT ALERT_ID FROM RAW.CUSTOMER_ALERT WHERE ALERT_ID > 1", DB, "RAW", run_explain=True)
    assert "REJECTED" in rev.tool_findings_text(ctx) and "invalid identifier 'NOPE'" in rev.tool_findings_text(ctx)


# ------------------------------------------------------------------- prompt
def test_prompt_carries_sql_intent_real_structures_and_the_app_findings(tmp_path):
    rev, _, audit = build(tmp_path)
    ctx = rev.prepare(ORIGINAL, DB, "RAW")
    p = rev.create_prompt(ctx, "Count unresolved alerts by region", evidence="")
    assert p.workflow_key == "SQL_REVIEW" and p.metadata_origin == "snowflake_information_schema"
    assert ORIGINAL in p.text and "Count unresolved alerts by region" in p.text
    assert f"### {DB}.RAW.CUSTOMER_ALERT" in p.text and "| ALERT_ID | NUMBER(12,0) | NO |" in p.text
    assert "not AI output and not validation by Snowflake" in p.text
    assert set(p.supplied_inputs) == {"sql", "business_intent", "tool_findings"}      # no evidence supplied
    assert ("review_prompt", "SUCCESS", "none") in ops(audit)


def test_supplied_evidence_is_recorded_and_credentials_are_still_blocked(tmp_path):
    rev, _, _ = build(tmp_path)
    ctx = rev.prepare(ORIGINAL, DB, "RAW")
    assert "evidence" in rev.create_prompt(ctx, "x", evidence="partitionsTotal=2").supplied_inputs
    with pytest.raises(Exception):
        rev.create_prompt(ctx, "x", evidence="connect with password=Hunter2!")


# ----------------------------------------------------------------- response
def test_review_response_validates_the_contract_and_the_review_rules(tmp_path):
    rev, _, audit = build(tmp_path)
    ctx = rev.prepare(ORIGINAL, DB, "RAW")
    p = rev.create_prompt(ctx, "Count unresolved alerts by region")
    r = rev.review_response(p, ORIGINAL, review_reply(p), origin_confirmed=True)
    assert r.status == "VALID" and r.base.handoff_id == p.handoff_id and r.original_matches is True
    assert ("review_validation", "SUCCESS", "none") in ops(audit)
    assert ("response_validation", "SUCCESS", "none") in ops(audit, "handoff_center")      # handoff history intact
    bad = rev.review_response(p, ORIGINAL, review_reply(p, original=ORIGINAL.replace("= NULL", "IS NULL")), True)
    assert bad.status == "INVALID" and ("review_validation", "FAILURE", "response_format") in ops(audit)


def test_analyzing_the_corrected_sql_shows_what_was_resolved_and_introduced(tmp_path):
    rev, _, _ = build(tmp_path)
    ctx = rev.prepare(ORIGINAL, DB, "RAW")
    p = rev.create_prompt(ctx, "x")
    rep = rev.review_response(p, ORIGINAL, review_reply(p), True)
    ca = rev.analyze_corrected(ctx, rep)
    assert any("never true" in f.message for f in ca.resolved)                 # the = NULL error is gone
    assert ca.introduced == () and ca.report.errors == []                    # a good correction introduces no warnings
    assert ca.new_notes and all(f.level == "info" for f in ca.new_notes)     # explicit-join notes are not regressions
    broken = rev.review_response(p, ORIGINAL, review_reply(p, corrected=CORRECTED.replace("c.REGION", "c.REGIONN", 1)), True)
    assert any(f.check == "missing_column" and "REGIONN" in f.message for f in rev.analyze_corrected(ctx, broken).introduced)
    assert rev.analyze_corrected(ctx, rev.review_response(p, ORIGINAL, "", True)) is None


# ------------------------------------------------- real result comparison
def test_equal_result_sets_are_reported_identical_regardless_of_row_order(tmp_path):
    rows = (("EMEA", 5), ("APAC", 2))
    rev, conn, audit = build(tmp_path, results={"A.RESOLVED_TS IS NULL": (("REGION", "N"), rows[::-1]),
                                                "A.RESOLVED_TS = NULL": (("REGION", "N"), rows)})
    ctx = rev.prepare(ORIGINAL, DB, "RAW")
    cmp_ = rev.compare_results(ORIGINAL, CORRECTED_STYLE_ONLY.replace("= NULL", "IS NULL"), ctx.analysis,
                               rev.sqldev.analyze(CORRECTED, ctx.load), acknowledge_errors=True)
    assert cmp_.identical is True and cmp_.same_order is False and cmp_.columns_match
    assert (cmp_.rows_original, cmp_.rows_corrected) == (2, 2)
    assert ("results_comparison", "SUCCESS", "none") in ops(audit)


def test_different_result_sets_are_reported_with_sample_rows(tmp_path):
    rev, _, _ = build(tmp_path, results={"A.RESOLVED_TS IS NULL": (("REGION", "N"), (("EMEA", 5), ("APAC", 9))),
                                         "A.RESOLVED_TS = NULL": (("REGION", "N"), (("EMEA", 5),))})
    ctx = rev.prepare(ORIGINAL, DB, "RAW")
    c = rev.compare_results(ORIGINAL, CORRECTED, ctx.analysis, rev.sqldev.analyze(CORRECTED, ctx.load), True)
    assert c.identical is False and c.only_in_original == () and c.only_in_corrected == (("APAC", 9),)


def test_numeric_representation_differences_do_not_cause_false_differences(tmp_path):
    rev, _, _ = build(tmp_path, results={"A.RESOLVED_TS IS NULL": (("V",), ((Decimal("2.50"),),)),
                                         "A.RESOLVED_TS = NULL": (("V",), ((2.5,),))})
    ctx = rev.prepare(ORIGINAL, DB, "RAW")
    assert rev.compare_results(ORIGINAL, CORRECTED, ctx.analysis, rev.sqldev.analyze(CORRECTED, ctx.load), True).identical is True


def test_truncated_results_make_the_comparison_inconclusive_not_false(tmp_path):
    big = tuple((i,) for i in range(5000))
    rev, _, _ = build(tmp_path, result_columns=("N",), result_rows=big)
    sql_a, sql_b = "SELECT ALERT_ID FROM RAW.CUSTOMER_ALERT WHERE ALERT_ID > 1", "SELECT ALERT_ID FROM RAW.CUSTOMER_ALERT WHERE ALERT_ID > 0"
    ctx = rev.prepare(sql_a, DB, "RAW")
    c = rev.compare_results(sql_a, sql_b, ctx.analysis, rev.sqldev.analyze(sql_b, ctx.load))
    assert c.identical is None and "capped" in c.inconclusive_reason


def test_comparison_refuses_non_select_and_unacknowledged_errors_and_sends_nothing(tmp_path):
    rev, conn, _ = build(tmp_path)
    ctx = rev.prepare(ORIGINAL, DB, "RAW")
    corrected_rep = rev.sqldev.analyze(CORRECTED, ctx.load)
    with pytest.raises(ExecutionRefused, match="analysis reported"):
        rev.compare_results(ORIGINAL, CORRECTED, ctx.analysis, corrected_rep)            # original has an error
    ddl_rep = rev.sqldev.analyze("DROP TABLE RAW.PRODUCT", ctx.load)
    with pytest.raises(ExecutionRefused):
        rev.compare_results("DROP TABLE RAW.PRODUCT", CORRECTED, ddl_rep, corrected_rep, True)
    assert not any(s.startswith(("SELECT c.REGION", "DROP")) for s in conn.statements)


# --------------------------------------------------------------------- audit
def test_audit_holds_no_sql_names_or_data(tmp_path):
    rev, _, audit = build(tmp_path, results={"RESOLVED_TS": (("SECRET_COL",), (("SECRET-VALUE",),))})
    ctx = rev.prepare(ORIGINAL, DB, "RAW")
    p = rev.create_prompt(ctx, "DISTINCTIVE-INTENT")
    rep = rev.review_response(p, ORIGINAL, review_reply(p), True)
    rev.compare_results(ORIGINAL, CORRECTED, ctx.analysis, rev.sqldev.analyze(CORRECTED, ctx.load), True)
    raw = (audit.audit_dir / LOG_FILENAME).read_text(encoding="utf-8")
    for leaked in ("DISTINCTIVE-INTENT", "SECRET", "CUSTOMER_ALERT", "RESOLVED_TS", "SELECT", "REGION"):
        assert leaked not in raw


def test_review_modules_have_no_ai_or_network_dependency():
    import inspect
    from copilot.services import sql_review_service
    src = inspect.getsource(sql_review_service)
    for banned in ("anthropic", "import requests", "urllib", "http://", "https://", "openai"):
        assert banned not in src
