"""MetadataService tests with a fake connector: no network, no credentials."""
import pytest

from config.settings import PROJECT_ROOT, load_settings
from copilot.services.metadata_service import (
    EVIDENCE_DECLARED, EVIDENCE_NAME, EVIDENCE_VIEW, ColumnInfo, MetadataService,
    extract_view_lineage, format_data_type, infer_name_match_edges,
)
from copilot.services.snowflake_service import SnowflakeService
from copilot.services.sql_script_service import load_script

SETTINGS = load_settings(env={"SNOWFLAKE_CONNECTION_NAME": "x"}, load_dotenv_file=False)


class ProgrammingError(Exception):
    errno = 2003
    msg = "SQL access control error: Insufficient privileges to operate on database 'SECRET_DB'"


class RoutedCursor:
    def __init__(self, conn):
        self.conn, self.description, self.rows = conn, None, []

    def execute(self, sql, params=None, timeout=None):
        self.conn.seen.append(sql)
        for needle, result in self.conn.routes:
            if needle in sql:
                if isinstance(result, Exception):
                    raise result
                cols, rows = result
                self.description, self.rows = tuple((c,) for c in cols), list(rows)
                return
        self.description, self.rows = (("X",),), []

    def fetchmany(self, n): return self.rows[:n]
    def close(self): pass


class RoutedConn:
    def __init__(self, routes): self.routes, self.seen = routes, []
    def cursor(self): return RoutedCursor(self)
    def close(self): pass


def make_service(routes):
    conn = RoutedConn(routes)
    return MetadataService(SnowflakeService(SETTINGS, connect_fn=lambda **kw: conn)), conn


VIEW_SQL = next(s.text for s in load_script("01", PROJECT_ROOT / "sql")
                if s.text.startswith("CREATE OR REPLACE VIEW"))


# ------------------------------------------------------------------ pure logic
@pytest.mark.parametrize("args,expected", [
    (("TEXT", 100, None, None), "VARCHAR(100)"),
    (("NUMBER", None, 10, 0), "NUMBER(10,0)"),
    (("NUMBER", None, 38, None), "NUMBER(38,0)"),
    (("TIMESTAMP_NTZ", None, None, None), "TIMESTAMP_NTZ"),
    (("", None, None, None), "UNKNOWN"),
])
def test_format_data_type(args, expected):
    assert format_data_type(*args) == expected


def test_view_lineage_from_the_real_view_definition():
    edges, notes = extract_view_lineage(VIEW_SQL, "STAGING", "STAGING", "STG_CUSTOMER_ALERT")
    by_target = {}
    for e in edges:
        by_target.setdefault(e.target_column, set()).add((e.source_table, e.source_column))
    assert by_target["ALERT_ID"] == {("RAW.CUSTOMER_ALERT", "ALERT_ID")}
    assert by_target["PRODUCT_ID"] == {("RAW.CUSTOMER", "PRODUCT_ID")}
    assert by_target["REGION"] == {("RAW.CUSTOMER", "REGION")}
    assert by_target["MODEL_CODE"] == {("RAW.PRODUCT", "MODEL_CODE")}
    assert by_target["SEVERITY_RANK"] == {("RAW.CUSTOMER_ALERT", "SEVERITY")}
    assert by_target["RESOLUTION_HOURS"] == {("RAW.CUSTOMER_ALERT", "ALERT_TS"), ("RAW.CUSTOMER_ALERT", "RESOLVED_TS")}
    assert all(e.evidence == EVIDENCE_VIEW and e.confidence == "high" for e in edges)
    assert all(e.target_table == "STAGING.STG_CUSTOMER_ALERT" for e in edges)
    assert notes == []
    case_edge = next(e for e in edges if e.target_column == "SEVERITY_RANK")
    assert "CASE" in case_edge.detail.upper()


def test_view_lineage_select_star_is_noted_not_guessed():
    edges, notes = extract_view_lineage("CREATE VIEW V AS SELECT * FROM RAW.T", "S", "S", "V")
    assert edges == [] and any("SELECT *" in n for n in notes)


def test_view_lineage_unparsable_definition_is_reported():
    edges, notes = extract_view_lineage("CREATE VIEW AS AS (((", "S", "S", "V")
    assert edges == [] and notes


def test_view_lineage_ignores_cte_names_and_uses_default_schema():
    sql = "CREATE VIEW V AS WITH c AS (SELECT a FROM t1) SELECT a AS out FROM c"
    edges, _ = extract_view_lineage(sql, "DEFSCH", "DEFSCH", "V")
    assert all("C" != e.source_table.split(".")[-1] for e in edges)


def col(schema, table, name):
    return ColumnInfo(schema, table, name, 1, "NUMBER", True, None, 10, 0, "", "")


def test_name_match_inference_is_low_confidence_and_needs_an_owner():
    cols = [col("RAW", "CUSTOMER", "CUSTOMER_ID"), col("RAW", "CUSTOMER_ALERT", "CUSTOMER_ID"),
            col("ANALYTICS", "FACT", "CUSTOMER_ID"), col("RAW", "A", "ORPHAN_ID"), col("RAW", "B", "ORPHAN_ID")]
    edges = infer_name_match_edges(cols)
    assert {(e.source_table, e.target_table) for e in edges} == {
        ("RAW.CUSTOMER", "RAW.CUSTOMER_ALERT"), ("RAW.CUSTOMER", "ANALYTICS.FACT")}
    assert all(e.evidence == EVIDENCE_NAME and e.confidence == "low" for e in edges)  # ORPHAN_ID ignored


# ------------------------------------------------------------------ snapshot
HAPPY = [
    ("CURRENT_ACCOUNT", (("a", "b", "c", "d", "e", "f"), [("ACC", "MYROLE", "WH", "DB1", "RAW", "9.9")])),
    ("SHOW DATABASES", (("created_on", "name"), [("t", "DB2"), ("t", "DB1")])),
    ("INFORMATION_SCHEMA.SCHEMATA", (("SCHEMA_NAME",), [("RAW",), ("STAGING",)])),
    ("INFORMATION_SCHEMA.TABLES", (("c",) * 8, [
        ("RAW", "CUSTOMER", "BASE TABLE", 2010, 1234, "2026-01-01", "2026-01-02", "ours"),
        ("STAGING", "V", "VIEW", None, None, "2026-01-01", "2026-01-02", None)])),
    ("INFORMATION_SCHEMA.COLUMNS", (("c",) * 11, [
        ("RAW", "CUSTOMER", "CUSTOMER_ID", 1, "NUMBER", "NO", None, 10, 0, None, None),
        ("RAW", "CUSTOMER", "EMAIL", 2, "TEXT", "YES", 150, None, None, None, "mail")])),
    ("INFORMATION_SCHEMA.VIEWS", (("a", "b", "c"), [("STAGING", "V", "CREATE VIEW V AS SELECT x.A AS A2 FROM RAW.X x")])),
    ("SOURCE_TO_TARGET_MAP", (("c",) * 7, [("STAGING", "V", "A2", "ANALYTICS", "F", "A2", "Direct copy")])),
    ("DQ_DEFECT_LOG", (("c",) * 8, [("D01", "RAW", "CUSTOMER", "EMAIL", "NULL_VALUE", 25, None, "desc")])),
]


def test_snapshot_returns_exactly_what_snowflake_returned():
    svc, conn = make_service(HAPPY)
    snap = svc.snapshot("DB1")
    assert snap.errors == []
    assert snap.context["database"] == "RAW" or snap.context["role"] == "MYROLE"
    assert snap.databases == ["DB1", "DB2"]
    assert snap.schemas == ["RAW", "STAGING"]
    assert [(t.schema, t.name, t.table_type, t.row_count) for t in snap.tables] == [
        ("RAW", "CUSTOMER", "BASE TABLE", 2010), ("STAGING", "V", "VIEW", None)]
    cols = snap.columns_of("RAW", "CUSTOMER")
    assert [(c.name, c.display_type, c.nullable) for c in cols] == [
        ("CUSTOMER_ID", "NUMBER(10,0)", False), ("EMAIL", "VARCHAR(150)", True)]
    evidences = {e.evidence for e in snap.lineage}
    assert EVIDENCE_VIEW in evidences and EVIDENCE_DECLARED in evidences
    assert snap.defects[0]["defect_code"] == "D01" and snap.defects[0]["rows_affected"] == 25
    assert snap.queries_run >= 8


def test_snapshot_only_issues_read_only_statements():
    svc, conn = make_service(HAPPY)
    svc.snapshot("DB1")
    for sql in conn.seen:
        assert sql.lstrip().upper().startswith(("SELECT", "SHOW")), sql


def test_permission_error_shows_exact_message_and_nothing_is_fabricated():
    svc, _ = make_service([("INFORMATION_SCHEMA", ProgrammingError()),
                           ("GOVERNANCE", ProgrammingError()),
                           ("CURRENT_ACCOUNT", (("a",) * 6, [("A", "R", "W", "D", "S", "V")])),
                           ("SHOW DATABASES", (("name",), [("DB1",)]))])
    snap = svc.snapshot("SECRET_DB")
    assert snap.tables == [] and snap.columns == [] and snap.lineage == [] and snap.defects == []
    assert snap.errors, "errors must be surfaced"
    sections = {s for s, _, _ in snap.errors}
    assert {"schemas", "tables", "columns", "views"} <= sections
    for _, category, message in snap.errors:
        assert category == "permission"
        assert "Insufficient privileges to operate on database 'SECRET_DB'" in message
    assert snap.context["role"] == "R"  # the parts that worked are still real


def test_empty_database_yields_empty_lists_not_placeholders():
    svc, _ = make_service([("CURRENT_ACCOUNT", (("a",) * 6, [("A", "R", "W", "D", "S", "V")]))])
    snap = svc.snapshot("EMPTY")
    assert snap.tables == [] and snap.columns == [] and snap.lineage == [] and snap.defects == []


def test_schema_filter_is_bound_not_interpolated():
    svc, conn = make_service(HAPPY)
    svc.snapshot("DB1", schema="RAW'; DROP TABLE x; --")
    assert not any("DROP TABLE" in s for s in conn.seen)


def test_identifier_is_quoted_against_injection():
    svc, conn = make_service(HAPPY)
    svc.snapshot('DB"; DROP TABLE x; --')
    assert not any('DB";' in s for s in conn.seen)
    assert any('"DB""; DROP TABLE x; --".INFORMATION_SCHEMA' in s for s in conn.seen)


def test_exact_row_count_success_and_permission_failure():
    svc, conn = make_service([("COUNT(*)", (("n",), [(42,)]))])
    rc = svc.exact_row_count("DB1", "RAW", "CUSTOMER")
    assert rc.value == 42 and rc.error_category == "none"
    assert 'FROM "DB1"."RAW"."CUSTOMER"' in conn.seen[0]

    svc2, _ = make_service([("COUNT(*)", ProgrammingError())])
    rc2 = svc2.exact_row_count("DB1", "RAW", "CUSTOMER")
    assert rc2.value is None and rc2.error_category == "permission"
    assert "Insufficient privileges" in rc2.error_message


# ------------------------------------------------- improvements: one login, honest labels
class MissingObject(Exception):
    errno = 2003
    msg = "SQL compilation error: Object 'DB1.GOVERNANCE.DQ_DEFECT_LOG' does not exist or not authorized."


def make_counting_service(routes, connect_error=None):
    conn = RoutedConn(routes)
    calls = []

    def connect_fn(**kw):
        calls.append(1)
        if connect_error:
            raise connect_error
        return conn

    return MetadataService(SnowflakeService(SETTINGS, connect_fn=connect_fn)), conn, calls


def test_full_snapshot_uses_exactly_one_connection():
    svc, conn, calls = make_counting_service(HAPPY)
    snap = svc.snapshot("DB1")
    assert snap.queries_run >= 8 and len(calls) == 1


def test_exact_row_counts_share_one_connection():
    from copilot.services.metadata_service import TableInfo
    svc, conn, calls = make_counting_service([("COUNT(*)", (("n",), [(7,)]))])
    tables = [TableInfo("RAW", f"T{i}", "BASE TABLE", None, None, "", "", "") for i in range(5)]
    results = svc.exact_row_counts("DB1", tables)
    assert [r.value for r in results] == [7] * 5 and len(calls) == 1


def test_connection_failure_is_reported_once_not_per_query():
    class OperationalError(Exception):
        errno = 250001
        msg = "Failed to connect to DB"

    svc, _, calls = make_counting_service([], connect_error=OperationalError())
    snap = svc.snapshot("DB1")
    assert len(snap.errors) == 1 and snap.errors[0][0] == "connection" and snap.errors[0][1] == "connection"
    assert snap.queries_run == 0 and len(calls) == 1


def test_missing_optional_objects_become_notes_not_errors():
    routes = [("SOURCE_TO_TARGET_MAP", MissingObject()), ("DQ_DEFECT_LOG", MissingObject())] + HAPPY
    svc, _, _ = make_counting_service(routes)
    snap = svc.snapshot("DB1")
    assert snap.errors == []                                   # nothing red
    assert snap.defects == []                                  # nothing invented
    joined = " ".join(snap.notes)
    assert "declared mapping: not found" in joined and "defect register: not found" in joined
    assert "setup_snowflake.py" in joined                      # tells the user what to do


def test_missing_core_object_is_still_an_error_labelled_not_found():
    routes = [("INFORMATION_SCHEMA.TABLES", MissingObject())] + HAPPY
    svc, _, _ = make_counting_service(routes)
    snap = svc.snapshot("DB1")
    assert [(s, c) for s, c, _ in snap.errors] == [("tables", "not_found")]
    assert "does not exist or not authorized" in snap.errors[0][2]   # exact Snowflake text kept


def test_sample_detection_and_note_when_foreign_tables_only():
    svc, _, _ = make_counting_service(HAPPY)          # HAPPY tables are not marked as our sample
    snap = svc.snapshot("DB1")
    assert snap.sample_detected is False
    assert any("not detected" in n for n in snap.notes)

    marked = [r if "INFORMATION_SCHEMA.TABLES" not in r[0] else
              (r[0], (r[1][0], [("RAW", "CUSTOMER", "BASE TABLE", 1, 1, "", "", "COPILOT_SYNTHETIC_SAMPLE: x")]))
              for r in HAPPY]
    snap2 = make_counting_service(marked)[0].snapshot("DB1")
    assert snap2.sample_detected is True and not any("not detected" in n for n in snap2.notes)
