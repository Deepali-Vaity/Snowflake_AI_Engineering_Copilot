"""Regressions found by running the SQL Developer workflow against the real Snowflake sample data."""
import pytest

from config.settings import PROJECT_ROOT, load_settings
from copilot.services.artifact_service import ArtifactService
from copilot.services.audit_service import AuditService
from copilot.services.handoff_service import HandoffCenterService
from copilot.services.metadata_service import MetadataService
from copilot.services.prompt_builder import PromptBuilder
from copilot.services.prompt_service import PromptService
from copilot.services.response_validator import ResponseValidator
from copilot.services.snowflake_service import SnowflakeService
from copilot.services.sql_analysis import SqlAnalyzer
from copilot.services.sql_developer_service import SqlDeveloperService, TableRef
from copilot.services.structure_compare import ST_MISSING_SOURCE, ST_MISSING_TARGET, ST_SUGGESTED, compare_structures, plausible_rename
from tests.fake_snowflake import FakeConn
from tests.structures import all_structures, alert, fact, make

ENV = {"SNOWFLAKE_ACCOUNT": "a", "SNOWFLAKE_USER": "u", "SNOWFLAKE_PASSWORD": "pw", "SNOWFLAKE_ROLE": "R"}
DB = "COPILOT_SAMPLE_DB"


def build(tmp_path):
    conn = FakeConn(all_structures())
    sf = SnowflakeService(load_settings(env=ENV, load_dotenv_file=False), connect_fn=lambda **kw: conn)
    audit = AuditService(tmp_path / "audit")
    hc = HandoffCenterService(PromptBuilder(PromptService(PROJECT_ROOT / "prompts")), ResponseValidator(),
                              ArtifactService(tmp_path / "out"), audit)
    return SqlDeveloperService(MetadataService(sf), sf, hc, audit), conn


# ---- 1. look-alike names must not be suggested as renames
@pytest.mark.parametrize("a,b,expected", [
    ("ALERT_CODE", "ALERT_DATE", False),           # shares only a prefix: the false suggestion seen live
    ("CUSTOMER_REF", "CUSTOMER_ID", False),
    ("STATUS", "SEVERITY", False),
    ("CUSTOMER_IDENT", "CUSTOMER_ID", True),       # extra word
    ("CUSTMER_ID", "CUSTOMER_ID", True),           # typo
    ("EMAILL", "EMAIL", True),
    ("CUST_ID", "CUSTOMER_ID", True),              # abbreviation
    ("SEVRITY", "SEVERITY", True),
])
def test_rename_suggestions_require_plausibility(a, b, expected):
    assert plausible_rename(a, b) is expected


def test_alert_code_is_no_longer_suggested_as_alert_date():
    comp = compare_structures(alert(), fact())
    assert not any(r.status == ST_SUGGESTED and "ALERT_DATE" in r.detail for r in comp.rows)
    code = next(r for r in comp.rows if r.source_column == "ALERT_CODE")
    assert code.status == ST_MISSING_TARGET


# ---- 2. identity (AUTOINCREMENT) columns are filled by Snowflake
def test_identity_column_is_not_reported_as_needing_a_value():
    comp = compare_structures(alert(), fact())
    key = next(r for r in comp.rows if r.target_column == "ALERT_KEY")
    assert key.status == ST_MISSING_SOURCE and key.nullability == ""


def test_non_identity_not_null_column_is_still_reported():
    tgt = make("T", "B", [("ID", "NUMBER(10,0)", False), ("NEEDED", "VARCHAR(5)", False)])
    row = next(r for r in compare_structures(make("S", "A", [("ID", "NUMBER(10,0)", False)]), tgt).rows
               if r.target_column == "NEEDED")
    assert "NOT NULL" in row.nullability


def test_insert_into_table_with_identity_column_has_no_not_null_warning():
    r = SqlAnalyzer(all_structures()).analyze(
        "INSERT INTO ANALYTICS.FACT_CUSTOMER_ALERT (ALERT_ID, SEVERITY) "
        "SELECT a.ALERT_ID, a.SEVERITY FROM RAW.CUSTOMER_ALERT a WHERE a.ALERT_ID > 1")
    assert not [f for f in r.findings if f.check == "insert_mapping"]


def test_identity_flag_is_read_from_snowflake_metadata(tmp_path):
    dev, conn = build(tmp_path)
    load = dev.load_structures(TableRef(DB, "ANALYTICS", "FACT_CUSTOMER_ALERT"))
    assert load.source.column("ALERT_KEY").is_identity is True and load.source.column("ALERT_ID").is_identity is False
    assert any("IS_IDENTITY" in s for s in conn.statements)


# ---- 3. SQL that joins tables beyond source/target: offer to load them
SQL_WITH_EXTRA = ("SELECT a.ALERT_ID, c.REGION FROM RAW.CUSTOMER_ALERT a LEFT JOIN RAW.CUSTOMER c "
                  "ON a.CUSTOMER_ID = c.CUSTOMER_ID WHERE a.SEVERITY = 'HIGH'")


def test_referenced_tables_without_metadata_are_detected_and_skipped_honestly(tmp_path):
    dev, _ = build(tmp_path)
    load = dev.load_structures(TableRef(DB, "RAW", "CUSTOMER_ALERT"))
    rep = dev.analyze(SQL_WITH_EXTRA, load)
    assert any(f.check == "table_unknown" and "RAW.CUSTOMER" in f.message for f in rep.warnings)
    refs = dev.unknown_table_refs([rep], load)
    assert [(r.database, r.schema.upper(), r.table.upper()) for r in refs] == [(DB, "RAW", "CUSTOMER")]


def test_loading_the_extra_table_enables_the_checks_that_were_skipped(tmp_path):
    dev, conn = build(tmp_path)
    load = dev.load_structures(TableRef(DB, "RAW", "CUSTOMER_ALERT"))
    bad = "SELECT a.ALERT_ID, c.EMAILL FROM RAW.CUSTOMER_ALERT a JOIN RAW.CUSTOMER c ON a.CUSTOMER_ID = c.CUSTOMER_ID"
    before = dev.analyze(bad, load)
    assert not any(f.check == "missing_column" for f in before.errors)          # skipped: no metadata
    dev.load_additional(load, dev.unknown_table_refs([before], load))
    after = dev.analyze(bad, load)
    assert any(f.check == "missing_column" and "EMAILL" in f.message and "EMAIL" in f.message for f in after.errors)
    assert not any(f.check == "table_unknown" for f in after.findings)
    assert dev.unknown_table_refs([after], load) == []                           # nothing left to offer


def test_missing_extra_table_is_reported_exactly_and_not_retried_forever(tmp_path):
    dev, _ = build(tmp_path)
    load = dev.load_structures(TableRef(DB, "RAW", "CUSTOMER_ALERT"))
    rep = dev.analyze("SELECT x.A FROM RAW.GHOST x WHERE x.A = 1", load)
    dev.load_additional(load, dev.unknown_table_refs([rep], load))
    assert load.extra == [] and load.extra_errors and load.extra_errors[0][1] == "not_found"
    assert "GHOST" in load.extra_errors[0][2]
    assert dev.unknown_table_refs([rep], load) == []                             # already tried; do not loop


def test_ddl_targets_and_ctes_are_not_offered_for_loading(tmp_path):
    dev, _ = build(tmp_path)
    load = dev.load_structures(TableRef(DB, "RAW", "CUSTOMER_ALERT"))
    r1 = dev.analyze("CREATE TABLE RAW.NEW_ONE (A NUMBER)", load)
    r2 = dev.analyze("WITH x AS (SELECT ALERT_ID FROM RAW.CUSTOMER_ALERT WHERE ALERT_ID > 1) SELECT * FROM x", load)
    assert dev.unknown_table_refs([r1, r2], load) == []


def test_unqualified_and_two_part_references_default_to_the_source_location(tmp_path):
    dev, _ = build(tmp_path)
    load = dev.load_structures(TableRef(DB, "RAW", "CUSTOMER_ALERT"))
    refs = dev.unknown_table_refs([dev.analyze("SELECT 1 FROM CUSTOMER c WHERE c.CUSTOMER_ID = 1", load),
                                   dev.analyze("SELECT 1 FROM ANALYTICS.FACT_CUSTOMER_ALERT f WHERE f.ALERT_ID = 1", load)], load)
    assert [(r.database, r.schema.upper(), r.table.upper()) for r in refs] == [
        (DB, "RAW", "CUSTOMER"), (DB, "ANALYTICS", "FACT_CUSTOMER_ALERT")]


# ---- 4. multi-statement input is split so each statement is analysed and gated on its own
def test_multi_statement_blocks_are_split_and_single_statements_are_untouched():
    from copilot.services.sql_developer_service import split_statements
    single = "-- keep my comment\nSELECT  1 AS  one"
    assert split_statements(single) == [single.strip()]
    parts = split_statements("SELECT a FROM t WHERE x = 1; DROP TABLE t; INSERT INTO t SELECT 1")
    assert len(parts) == 3 and parts[0].startswith("SELECT") and parts[1].startswith("DROP") and parts[2].startswith("INSERT")
    assert split_statements("SELEC FROM") == ["SELEC FROM"]            # unparsable: left for the analyzer to report
    assert split_statements("   ") == [""]                              # nothing to split; analyzer reports "no SQL"


def test_each_split_statement_gets_its_own_eligibility(tmp_path):
    from copilot.services.sql_developer_service import split_statements
    dev, _ = build(tmp_path)
    load = dev.load_structures(TableRef(DB, "RAW", "CUSTOMER_ALERT"))
    reports = [dev.analyze(p, load) for p in split_statements("SELECT ALERT_ID FROM RAW.CUSTOMER_ALERT WHERE ALERT_ID > 1; DROP TABLE RAW.PRODUCT")]
    assert [r.statements[0].executable for r in reports] == [True, False]
    assert all(r.statement_count == 1 for r in reports)


# ---- 5. analysis errors need an explicit acknowledgement before a SELECT can run
def test_select_with_analysis_errors_needs_explicit_acknowledgement(tmp_path):
    from copilot.services.sql_developer_service import ExecutionRefused
    dev, conn = build(tmp_path)
    load = dev.load_structures(TableRef(DB, "RAW", "CUSTOMER_ALERT"))
    load = dev.load_additional(load, [TableRef(DB, "RAW", "CUSTOMER")])
    cartesian = "SELECT a.ALERT_ID FROM RAW.CUSTOMER_ALERT a, RAW.CUSTOMER c WHERE a.ALERT_ID > 0"
    rep = dev.analyze(cartesian, load)
    assert rep.errors and rep.statements[0].executable
    with pytest.raises(ExecutionRefused, match="cartesian product|analysis reported 1 error"):
        dev.approve(cartesian, rep)
    assert conn.statements.count(cartesian) == 0
    approval = dev.approve(cartesian, rep, acknowledge_errors=True)
    dev.execute(cartesian, approval, preview_rows=10)
    assert conn.statements[-1].startswith("SELECT * FROM (") and conn.statements[-1].rstrip().endswith("LIMIT 10")


def test_clean_select_needs_no_acknowledgement(tmp_path):
    dev, _ = build(tmp_path)
    load = dev.load_structures(TableRef(DB, "RAW", "CUSTOMER_ALERT"))
    ok = "SELECT ALERT_ID FROM RAW.CUSTOMER_ALERT WHERE ALERT_ID > 1"
    assert dev.approve(ok, dev.analyze(ok, load)).sql_sha256
