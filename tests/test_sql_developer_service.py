"""SQL Developer workflow: structures -> prompt -> analysis -> guarded execution. Fake Snowflake only."""
import json

import pytest

from config.settings import PROJECT_ROOT, load_settings
from copilot.services.artifact_service import ArtifactService
from copilot.services.audit_service import LOG_FILENAME, AuditService
from copilot.services.handoff_service import HandoffCenterService
from copilot.services.metadata_service import MetadataService
from copilot.services.prompt_builder import PromptBuilder
from copilot.services.prompt_service import PromptError, PromptService
from copilot.services.response_validator import ResponseValidator
from copilot.services.snowflake_service import SnowflakeService, SnowflakeServiceError
from copilot.services.sql_developer_service import (
    Approval, ExecutionRefused, SqlDeveloperService, StructureLoad, TableRef, apply_preview_limit,
    extract_sql_blocks, sql_fingerprint,
)
from tests.fake_snowflake import FakeConn
from tests.structures import all_structures

ENV = {"SNOWFLAKE_ACCOUNT": "a", "SNOWFLAKE_USER": "u", "SNOWFLAKE_PASSWORD": "pw", "SNOWFLAKE_ROLE": "R",
       "COPILOT_MAX_RESULT_ROWS": "50"}
DB = "COPILOT_SAMPLE_DB"
SRC = TableRef(DB, "RAW", "CUSTOMER_ALERT")
TGT = TableRef(DB, "ANALYTICS", "FACT_CUSTOMER_ALERT")
SELECT = "SELECT ALERT_ID FROM RAW.CUSTOMER_ALERT WHERE SEVERITY = 'HIGH'"


def build(tmp_path, **conn_kw):
    conn = FakeConn(all_structures(), **conn_kw)
    sf = SnowflakeService(load_settings(env=ENV, load_dotenv_file=False), connect_fn=lambda **kw: conn)
    audit = AuditService(tmp_path / "audit")
    hc = HandoffCenterService(PromptBuilder(PromptService(PROJECT_ROOT / "prompts")), ResponseValidator(),
                              ArtifactService(tmp_path / "out"), audit)
    return SqlDeveloperService(MetadataService(sf), sf, hc, audit), conn, audit


def ops(audit):
    return [(r.operation_type, r.status, r.error_category) for r in audit.read_all() if r.module == "sql_developer"]


# ------------------------------------------------------------------ structures
def test_load_structures_returns_real_columns_pk_and_comparison(tmp_path):
    dev, conn, audit = build(tmp_path)
    load = dev.load_structures(SRC, TGT)
    assert load.errors == [] and load.source.qualified == f"{DB}.RAW.CUSTOMER_ALERT"
    assert [c.name for c in load.source.columns][:3] == ["ALERT_ID", "CUSTOMER_ID", "ALERT_TS"]
    assert load.source.primary_key == ("ALERT_ID",) and load.source.row_count == 15000
    assert load.target.qualified.endswith("ANALYTICS.FACT_CUSTOMER_ALERT")
    assert load.comparison is not None and load.comparison.counts["matched"] >= 9
    assert ops(audit) == [("metadata_retrieval", "SUCCESS", "none"), ("structure_comparison", "SUCCESS", "none")]


def test_both_tables_are_fetched_over_one_connection(tmp_path):
    conns = []
    fake = FakeConn(all_structures())
    sf = SnowflakeService(load_settings(env=ENV, load_dotenv_file=False),
                          connect_fn=lambda **kw: (conns.append(1), fake)[1])
    meta = MetadataService(sf)
    res = meta.table_structures([(DB, "RAW", "CUSTOMER_ALERT"), (DB, "ANALYTICS", "FACT_CUSTOMER_ALERT")])
    assert len(conns) == 1 and all(r.structure for r in res)


def test_source_only_has_no_comparison(tmp_path):
    dev, _, _ = build(tmp_path)
    load = dev.load_structures(SRC, None)
    assert load.target is None and load.comparison is None and load.source is not None


def test_missing_target_table_reports_exact_error_and_invents_nothing(tmp_path):
    dev, _, audit = build(tmp_path)
    load = dev.load_structures(SRC, TableRef(DB, "ANALYTICS", "NOPE"))
    assert load.source is not None and load.target is None and load.comparison is None
    side, category, message = load.errors[0]
    assert side == "target" and category == "not_found" and "ANALYTICS.NOPE" in message
    assert ops(audit)[0] == ("metadata_retrieval", "FAILURE", "not_found")


def test_incomplete_references_are_rejected_without_querying(tmp_path):
    dev, conn, _ = build(tmp_path)
    load = dev.load_structures(TableRef("", "RAW", "X"), None)
    assert load.errors and load.errors[0][1] == "validation" and load.source is None
    assert conn.log == []


def test_lower_case_input_resolves_to_the_stored_upper_case_object(tmp_path):
    dev, _, _ = build(tmp_path)
    load = dev.load_structures(TableRef(DB.lower(), "raw", "customer_alert"))
    assert load.source is not None and load.source.name == "CUSTOMER_ALERT"


def test_identifiers_are_quoted_and_values_bound_in_metadata_queries(tmp_path):
    dev, conn, _ = build(tmp_path)
    dev.load_structures(TableRef('DB"; DROP TABLE x; --', "RAW", "T"))
    sent = " ".join(conn.statements)
    # the hostile name stays inside ONE quoted identifier (embedded quote doubled); no second statement exists
    assert '"DB""; DROP TABLE X; --".INFORMATION_SCHEMA.TABLES' in sent
    assert ";" not in sent.replace('"DB""; DROP TABLE X; --"', "X")        # nothing outside the quoted name


# ---------------------------------------------------------------------- prompt
def test_prompt_contains_real_structures_comparison_and_all_user_inputs(tmp_path):
    dev, _, audit = build(tmp_path)
    load = dev.load_structures(SRC, TGT)
    prompt = dev.create_prompt(load, {"requirement": "Load alerts into the fact table",
                                      "existing_sql": "SELECT 1 FROM DUAL", "constraints": "No CTEs please"})
    t = prompt.text
    assert prompt.workflow_key == "SQL_GENERATION" and prompt.metadata_origin == "snowflake_information_schema"
    assert f"### {DB}.RAW.CUSTOMER_ALERT" in t and f"### {DB}.ANALYTICS.FACT_CUSTOMER_ALERT" in t
    assert "| ALERT_ID | NUMBER(12,0) | NO |" in t
    assert "Source-to-target structure comparison" in t and "Matched by name:" in t
    for needle in ("Load alerts into the fact table", "SELECT 1 FROM DUAL", "No CTEs please"):
        assert needle in t
    assert "REVIEW REQUIRED BEFORE EXECUTION" in t and "preview SELECT" in t
    assert ("prompt_generation", "SUCCESS", "none") in ops(audit)


def test_prompt_needs_source_metadata_and_a_requirement(tmp_path):
    dev, _, audit = build(tmp_path)
    with pytest.raises(ValueError):
        dev.create_prompt(StructureLoad(), {"requirement": "x"})
    load = dev.load_structures(SRC)
    with pytest.raises(PromptError):
        dev.create_prompt(load, {"requirement": "   "})
    assert ops(audit)[-1] == ("prompt_generation", "REJECTED", "input")


def test_prompt_blocks_credentials_in_any_field(tmp_path):
    dev, _, _ = build(tmp_path)
    load = dev.load_structures(SRC)
    with pytest.raises(PromptError):
        dev.create_prompt(load, {"requirement": "x", "constraints": "use password=Hunter2!"})


# ------------------------------------------------------------------- analysis
def test_analyze_uses_the_loaded_structures_and_audits_without_sql(tmp_path):
    dev, _, audit = build(tmp_path)
    load = dev.load_structures(SRC, TGT)
    rep = dev.analyze("SELECT a.NOPE FROM RAW.CUSTOMER_ALERT a WHERE a.SEVERITY = 'X'", load)
    assert any(f.check == "missing_column" for f in rep.errors)
    assert ops(audit)[-1] == ("sql_analysis", "FAILURE", "validation")
    assert "NOPE" not in (audit.audit_dir / LOG_FILENAME).read_text(encoding="utf-8")
    ok = dev.analyze(SELECT, load)
    assert ok.errors == [] and ops(audit)[-1] == ("sql_analysis", "SUCCESS", "none")


# ------------------------------------------------------------------- execution
def test_approved_single_select_runs_and_returns_real_rows(tmp_path):
    dev, conn, audit = build(tmp_path, result_columns=("ALERT_ID",), result_rows=((1,), (2,), (3,)))
    appr = dev.approve(SELECT)
    res = dev.execute(SELECT, appr)
    assert res.columns == ("ALERT_ID",) and res.rows == ((1,), (2,), (3,)) and not res.truncated
    assert conn.statements[-1] == SELECT
    assert ops(audit)[-1] == ("sql_execution", "SUCCESS", "none")


def test_execution_without_approval_is_refused_and_nothing_is_sent(tmp_path):
    dev, conn, audit = build(tmp_path)
    with pytest.raises(ExecutionRefused, match="not been approved"):
        dev.execute(SELECT, None)
    assert conn.statements == [] and ops(audit)[-1] == ("sql_execution", "REJECTED", "validation")


def test_changing_the_sql_after_approval_voids_the_approval(tmp_path):
    dev, conn, _ = build(tmp_path)
    appr = dev.approve(SELECT)
    with pytest.raises(ExecutionRefused, match="changed since approval"):
        dev.execute(SELECT + " OR 1=1", appr)
    assert conn.statements == []
    assert appr.sql_sha256 == sql_fingerprint(SELECT) == sql_fingerprint("  " + SELECT + "  \n")


@pytest.mark.parametrize("sql", [
    "DROP TABLE RAW.PRODUCT", "CREATE TABLE T (A NUMBER)", "DELETE FROM RAW.CUSTOMER WHERE CUSTOMER_ID = 1",
    "INSERT INTO RAW.PRODUCT (PRODUCT_ID) SELECT 1", "UPDATE RAW.CUSTOMER SET EMAIL = 'x' WHERE 1=1",
    "TRUNCATE TABLE RAW.PRODUCT", "SELECT 1; SELECT 2", "SELECT 1; DROP TABLE RAW.PRODUCT", "SELEC 1", "",
    "CALL my_proc()", "SHOW TABLES", "MERGE INTO RAW.PRODUCT USING RAW.PRODUCT s ON 1=1 WHEN MATCHED THEN DELETE",
])
def test_only_a_single_select_can_be_approved_or_executed(tmp_path, sql):
    dev, conn, audit = build(tmp_path)
    with pytest.raises(ExecutionRefused):
        dev.approve(sql)
    forged = Approval(sql_fingerprint(sql), "now")                       # even a forged approval cannot help
    with pytest.raises(ExecutionRefused, match="Only a single read-only SELECT"):
        dev.execute(sql, forged)
    assert conn.statements == []                                         # nothing ever reached Snowflake
    assert ops(audit)[-1] == ("sql_execution", "REJECTED", "validation")


def test_preview_wraps_the_select_with_a_row_limit(tmp_path):
    dev, conn, _ = build(tmp_path)
    dev.execute(SELECT, dev.approve(SELECT), preview_rows=25)
    sent = conn.statements[-1]
    assert sent.startswith("SELECT * FROM (\n") and sent.rstrip().endswith("LIMIT 25") and SELECT in sent
    assert apply_preview_limit("SELECT 1 -- trailing comment;", 5) == "SELECT * FROM (\nSELECT 1 -- trailing comment\n) LIMIT 5"


def test_server_row_cap_and_truncation_flag_apply(tmp_path):
    dev, _, _ = build(tmp_path, result_columns=("N",), result_rows=tuple((i,) for i in range(500)))
    res = dev.execute(SELECT, dev.approve(SELECT))
    assert res.row_count == 50 and res.truncated and res.max_rows == 50


def test_snowflake_errors_surface_exactly_and_are_audited(tmp_path):
    class ProgrammingError(Exception):
        errno = 904
        msg = "SQL compilation error: error line 1 at position 7 invalid identifier 'NOPE'"

    dev, conn, audit = build(tmp_path, fail_on={"FROM RAW.CUSTOMER_ALERT": ProgrammingError()})
    with pytest.raises(SnowflakeServiceError) as ei:
        dev.execute(SELECT, dev.approve(SELECT))
    assert "invalid identifier 'NOPE'" in ei.value.message
    assert ops(audit)[-1] == ("sql_execution", "FAILURE", "query")


# --------------------------------------------------------------------- explain
def test_explain_compiles_without_running_and_only_for_a_single_select(tmp_path):
    dev, conn, audit = build(tmp_path)
    res = dev.explain(SELECT)
    assert res.ok and "GlobalStats" in res.plan_text
    assert conn.statements[-1].startswith("EXPLAIN USING TEXT SELECT ALERT_ID")
    for bad in ("DROP TABLE RAW.PRODUCT", "SELECT 1; SELECT 2", "INSERT INTO RAW.PRODUCT (PRODUCT_ID) SELECT 1"):
        with pytest.raises(SnowflakeServiceError):
            dev.explain(bad)
    assert not any(s.upper().startswith("EXPLAIN USING TEXT DROP") for s in conn.statements)
    assert ("sql_explain", "SUCCESS", "none") in ops(audit)


def test_explain_returns_snowflakes_exact_compile_error(tmp_path):
    class ProgrammingError(Exception):
        errno = 904
        msg = "SQL compilation error: invalid identifier 'SEVRITY'"

    dev, _, audit = build(tmp_path, fail_on={"EXPLAIN": ProgrammingError()})
    res = dev.explain("SELECT SEVRITY FROM RAW.CUSTOMER_ALERT")
    assert not res.ok and "invalid identifier 'SEVRITY'" in res.message and res.error_category == "query"
    assert ops(audit)[-1] == ("sql_explain", "FAILURE", "query")


# ---------------------------------------------------------------- key probe
def test_duplicate_key_probe_reports_real_counts(tmp_path):
    dev, conn, audit = build(tmp_path, probe={"agg": (2010, 2000, 10, 10), "samples": [(200, 2), (400, 2)], "nulls": 0})
    load = dev.load_structures(TableRef(DB, "RAW", "CUSTOMER"))
    probe = dev.probe_duplicates(load.source, ["CUSTOMER_ID"])
    assert (probe.total_rows, probe.distinct_keys, probe.keys_with_duplicates, probe.extra_rows) == (2010, 2000, 10, 10)
    assert probe.samples == ((200, 2), (400, 2)) and not probe.is_unique
    assert all(s.upper().startswith(("SELECT", "WITH")) for s in conn.statements[-3:])        # read-only
    assert ops(audit)[-1] == ("key_probe", "SUCCESS", "none")


def test_probe_rejects_columns_that_are_not_in_the_table(tmp_path):
    dev, _, _ = build(tmp_path)
    load = dev.load_structures(SRC)
    with pytest.raises(SnowflakeServiceError):
        dev.probe_duplicates(load.source, ["NOT_A_COLUMN"])


# -------------------------------------------------------------------- export/misc
def test_export_script_states_provenance_and_marks_dml_for_review():
    text = SqlDeveloperService.export_script(
        [(1, "SELECT 1", "SELECT", "SELECT", 0, 0), (2, "INSERT INTO T SELECT 1;", "INSERT", "DML", 1, 2)],
        "MANUALLY PROVIDED CLAUDE RESPONSE", "hand-abc", True, "VALID")
    assert "MANUALLY PROVIDED CLAUDE RESPONSE | handoff hand-abc" in text and "Origin confirmed by the user: yes" in text
    assert "NOT EXECUTED BY THIS APPLICATION" in text and "1 error(s), 2 warning(s)" in text
    assert text.count("REVIEW REQUIRED BEFORE EXECUTION") == 1            # only the DML statement
    assert "SELECT 1;" in text and "INSERT INTO T SELECT 1;" in text and ";;" not in text


def test_extract_sql_blocks_modes():
    assert extract_sql_blocks("Intro\n```sql\nSELECT 1\n```\ntext\n```SQL\nSELECT 2\n```\n```python\nx=1\n```") == ["SELECT 1", "SELECT 2"]
    assert extract_sql_blocks("SELECT 1; SELECT 2") == ["SELECT 1; SELECT 2"]          # unfenced text = one block
    assert extract_sql_blocks("```python\nprint(1)\n```") == []                          # fences but no SQL
    assert extract_sql_blocks("") == [] and extract_sql_blocks("   ") == []


def test_history_lists_only_sql_developer_operations_newest_first(tmp_path):
    dev, _, audit = build(tmp_path)
    audit.record("other_module", "x", "SUCCESS")
    dev.load_structures(SRC)
    dev.analyze(SELECT, None)
    hist = dev.history()
    assert [r.operation_type for r in hist] == ["sql_analysis", "metadata_retrieval"]
    assert all(r.module == "sql_developer" for r in hist)


def test_audit_log_contains_no_sql_names_or_data(tmp_path):
    dev, _, audit = build(tmp_path, result_columns=("SECRET_COL",), result_rows=(("SECRET-VALUE",),))
    load = dev.load_structures(SRC, TGT)
    dev.create_prompt(load, {"requirement": "DISTINCTIVE-REQ"})
    dev.analyze(SELECT, load)
    dev.execute(SELECT, dev.approve(SELECT))
    raw = (audit.audit_dir / LOG_FILENAME).read_text(encoding="utf-8")
    for leaked in ("DISTINCTIVE-REQ", "SECRET", "ALERT_ID", "CUSTOMER_ALERT", "SEVERITY", "SELECT"):
        assert leaked not in raw
    for line in raw.splitlines():
        assert set(json.loads(line)) == {"operation_id", "module", "timestamp", "operation_type", "status",
                                         "duration_ms", "error_category"}


def test_no_ai_or_network_dependencies_in_the_workflow_modules():
    import inspect
    from copilot.services import sql_analysis, sql_developer_service, structure_compare
    for mod in (sql_analysis, structure_compare, sql_developer_service):
        src = inspect.getsource(mod)
        for banned in ("anthropic", "import requests", "urllib", "http://", "https://", "openai"):
            assert banned not in src, (mod.__name__, banned)
