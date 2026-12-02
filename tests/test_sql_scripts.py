"""Offline tests for the Phase 2 SQL scripts and the script runner (no network)."""
import logging
import re

import pytest
import sqlglot

from config.settings import PROJECT_ROOT
from copilot.services.snowflake_service import SnowflakeService
from copilot.services.sql_script_service import (
    SAMPLE_MARKER, SAMPLE_OBJECTS, SCRIPT_FILES, ScriptExecutionError, check_script_safety,
    find_foreign_objects, load_script, run_step, split_script,
)
from config.settings import load_settings

SQL_DIR = PROJECT_ROOT / "sql"
STEPS = list(SCRIPT_FILES)
logging.getLogger("sqlglot").setLevel(logging.ERROR)


def text(step):
    return (SQL_DIR / SCRIPT_FILES[step]).read_text(encoding="utf-8")


# ----------------------------------------------------------------- shipped scripts
def test_required_script_names_exist():
    for name in ("01_database_setup.sql", "02_sample_data.sql", "03_inject_dq_defects.sql",
                 "04_verification.sql"):
        assert (SQL_DIR / name).is_file(), name
    assert (SQL_DIR / "99_reset_sample_objects.sql").is_file()


@pytest.mark.parametrize("step", STEPS)
def test_script_passes_policy(step):
    stmts = load_script(step, SQL_DIR)
    assert stmts
    assert check_script_safety(stmts, allow_drop=(step == "reset")) == []


@pytest.mark.parametrize("step", STEPS)
def test_every_statement_parses_as_snowflake_sql(step):
    for s in load_script(step, SQL_DIR):
        parsed = [p for p in sqlglot.parse(s.text, read="snowflake") if p is not None]
        assert len(parsed) == 1, s.summary
        assert type(parsed[0]).__name__ != "Command", f"unparsed: {s.summary}"


@pytest.mark.parametrize("step", STEPS)
def test_no_admin_roles_grants_or_cortex_anywhere(step):
    code = "\n".join(s.text for s in load_script(step, SQL_DIR)).upper()
    for banned in ("ACCOUNTADMIN", "SECURITYADMIN", "USE ROLE", "GRANT ", "CORTEX", "CREATE WAREHOUSE",
                   "DROP DATABASE", "DROP SCHEMA"):
        assert banned not in code, f"{banned} found in {SCRIPT_FILES[step]}"


def test_setup_creates_required_schemas_and_tables():
    sql = text("01").upper()
    for schema in ("RAW", "STAGING", "ANALYTICS", "GOVERNANCE"):
        assert re.search(rf"CREATE SCHEMA IF NOT EXISTS {schema}\b", sql)
    for obj in ("RAW.CUSTOMER", "RAW.CUSTOMER_ALERT", "RAW.PRODUCT", "ANALYTICS.FACT_CUSTOMER_ALERT"):
        assert f"CREATE TABLE IF NOT EXISTS {obj}" in sql


def test_sample_objects_constant_matches_what_01_creates():
    created = set(re.findall(r"CREATE (?:OR REPLACE )?(?:TABLE|VIEW)(?: IF NOT EXISTS)? ([A-Z_]+\.[A-Z_]+)",
                             text("01").upper()))
    assert created == {f"{s}.{n}" for s, n in SAMPLE_OBJECTS}


def test_every_created_object_carries_sample_marker():
    for s in load_script("01", SQL_DIR):
        if s.verb == "CREATE":
            assert SAMPLE_MARKER in s.text, s.summary


def test_defect_codes_match_between_injection_and_verification():
    codes = lambda t: set(re.findall(r"'(D\d\d_[A-Z_]+)'", t))
    assert codes(text("03")) == codes(text("04")) and len(codes(text("03"))) >= 12


def test_data_is_synthetic():
    code = "\n".join(s.text for s in load_script("02", SQL_DIR))   # statements only, comments stripped
    assert "@example.com" in code and "'SYN'" in code
    assert "RANDOM(" not in code.upper()  # deterministic: no RANDOM()
    assert "CURRENT_" not in code.upper()  # and no dependence on the clock


def test_reset_is_gated_and_scoped():
    stmts = load_script("reset", SQL_DIR)
    verbs = [s.verb for s in stmts]
    gate_idx = next(i for i, s in enumerate(stmts) if "1 / IFF($CONFIRM_RESET" in s.text)
    assert gate_idx < verbs.index("DROP")                       # gate comes before any DROP
    assert "confirm_gate" in stmts[1].tags and "'NO'" in stmts[1].text   # default is refusal
    dropped = {re.sub(r"(?i)^DROP (TABLE|VIEW) IF EXISTS ", "", " ".join(s.text.split()))
               for s in stmts if s.verb == "DROP"}
    assert dropped == {f"{a}.{b}" for a, b in SAMPLE_OBJECTS}
    assert "WARNING" in text("reset").upper().splitlines()[1]    # warning is at the very top


# -------------------------------------------------------------------- splitter
def test_splitter_handles_strings_comments_and_dollar_quotes():
    sql = """
    -- @tag_one
    SELECT 'a;b' AS x;   -- trailing ; comment
    /* block ; comment */
    SELECT "weird;name" FROM t;
    EXECUTE IMMEDIATE $$ BEGIN RETURN 1; END; $$;
    SELECT 'it''s; fine'
    """
    stmts = split_script(sql)
    assert [s.verb for s in stmts] == ["SELECT", "SELECT", "EXECUTE", "SELECT"]
    assert stmts[0].tags == {"tag_one"} and stmts[1].tags == set()
    assert "'a;b'" in stmts[0].text and "it''s; fine" in stmts[3].text
    assert "BEGIN RETURN 1; END;" in stmts[2].text


def test_splitter_reports_line_numbers():
    stmts = split_script("SELECT 1;\n\n\nSELECT 2;")
    assert [s.line for s in stmts] == [1, 4]


@pytest.mark.parametrize("sql,fragment", [
    ("USE ROLE ACCOUNTADMIN", "forbidden"),
    ("GRANT SELECT ON TABLE t TO ROLE r", "not allowed"),
    ("CREATE WAREHOUSE w", "forbidden"),
    ("DROP DATABASE d", "forbidden"),
    ("DROP TABLE IF EXISTS RAW.T", "only allowed in the reset script"),
    ("SELECT SNOWFLAKE.CORTEX.COMPLETE('m','p')", "Cortex"),
    ("CALL my_proc()", "not allowed"),
])
def test_policy_rejects_bad_statements(sql, fragment):
    problems = check_script_safety(split_script(sql))
    assert problems and any(fragment.lower() in p.lower() for p in problems), problems


def test_policy_limits_drop_even_in_reset():
    assert check_script_safety(split_script("DROP TABLE IF EXISTS RAW.T"), allow_drop=True) == []
    assert check_script_safety(split_script("DROP TABLE RAW.T"), allow_drop=True)          # no IF EXISTS
    assert check_script_safety(split_script("DROP SCHEMA RAW"), allow_drop=True)


# ---------------------------------------------------------------------- runner
class Cur:
    def __init__(self, conn):
        self.conn, self.description = conn, None

    def execute(self, sql, *a, **k):
        self.conn.log.append(sql)
        for needle, exc in self.conn.fail_on.items():
            if needle in sql:
                raise exc
        if sql.upper().startswith("SHOW DATABASES"):
            self.rows = [("X",)] if self.conn.db_exists else []
        elif sql.upper().startswith(("SELECT", "WITH")):
            self.description, self.rows = (("CHECK",), ("STATUS",)), [("v", "PASS")]
        else:
            self.rows = []

    def fetchall(self): return self.rows
    def fetchmany(self, n): return self.rows[:n]
    def close(self): pass


class Conn:
    def __init__(self, db_exists=False, fail_on=None):
        self.db_exists, self.fail_on, self.log = db_exists, fail_on or {}, []

    def cursor(self): return Cur(self)


def test_runner_sets_db_skips_defaults_and_honours_tags():
    conn = Conn(db_exists=False)
    res = run_step(conn, "01", load_script("01", SQL_DIR), "my_db")
    assert conn.log[0] == "SET COPILOT_DB = 'MY_DB'"
    assert not any(s.startswith("SET COPILOT_DB = 'AI_ENGINEERING_DB'") for s in conn.log)  # @default skipped
    assert any(s.startswith("CREATE DATABASE") for s in conn.log)
    assert res.skipped == 1 and res.executed == 13


def test_runner_skips_create_database_when_it_exists():
    conn = Conn(db_exists=True)
    res = run_step(conn, "01", load_script("01", SQL_DIR), "my_db")
    assert not any(s.startswith("CREATE DATABASE") for s in conn.log)
    assert res.skipped == 2


def test_reset_gate_value_is_passed_through_and_defaults_to_no():
    conn = Conn()
    run_step(conn, "reset", load_script("reset", SQL_DIR), "my_db")
    assert "SET CONFIRM_RESET = 'NO'" in conn.log
    conn2 = Conn()
    run_step(conn2, "reset", load_script("reset", SQL_DIR), "my_db", confirm_reset="DELETE-SAMPLE-OBJECTS")
    assert "SET CONFIRM_RESET = 'DELETE-SAMPLE-OBJECTS'" in conn2.log


def test_runner_collects_select_results():
    conn = Conn()
    res = run_step(conn, "04", load_script("04", SQL_DIR), "my_db")
    assert len(res.result_sets) == 5 and res.result_sets[0][1] == ("CHECK", "STATUS")


def test_runner_stops_at_first_error_with_exact_message():
    class ProgrammingError(Exception):
        errno = 2003
        msg = "SQL access control error: Insufficient privileges to operate on schema 'RAW'"

    conn = Conn(fail_on={"CREATE SCHEMA IF NOT EXISTS RAW": ProgrammingError()})
    with pytest.raises(ScriptExecutionError) as ei:
        run_step(conn, "01", load_script("01", SQL_DIR), "my_db")
    e = ei.value
    assert e.category == "permission" and "Insufficient privileges" in e.message
    assert e.statement.verb == "CREATE" and e.statement.line == 27
    assert not any("STAGING" in s for s in conn.log)  # nothing ran after the failure


@pytest.mark.parametrize("bad", ["x; DROP TABLE t", "my db", "", "a'b"])
def test_runner_rejects_unsafe_database_names(bad):
    with pytest.raises(ValueError):
        run_step(Conn(), "04", load_script("04", SQL_DIR), bad)


def test_find_foreign_objects_flags_only_unmarked_tables():
    class MetaCur:
        description = (("A",), ("B",), ("C",))

        def execute(self, *a, **k): pass
        def fetchmany(self, n): return [("RAW", "CUSTOMER", f"{SAMPLE_MARKER}: ours"),
                                        ("RAW", "PRODUCT", "someone else's table"),
                                        ("RAW", "UNRELATED", None)]
        def close(self): pass

    class MetaConn:
        def cursor(self): return MetaCur()
        def close(self): pass

    svc = SnowflakeService(load_settings(env={"SNOWFLAKE_CONNECTION_NAME": "x"}, load_dotenv_file=False),
                           connect_fn=lambda **kw: MetaConn())
    assert find_foreign_objects(svc, "DB") == ["RAW.PRODUCT"]


# ------------------------------------------------- collision check now covers step 01
def test_preflight_covers_the_create_step():
    from copilot.services.sql_script_service import PREFLIGHT_STEPS
    assert "01" in PREFLIGHT_STEPS and {"02", "03", "reset"} <= set(PREFLIGHT_STEPS)
    assert "04" not in PREFLIGHT_STEPS            # verification is read-only


def test_find_foreign_objects_returns_empty_when_database_does_not_exist_yet():
    class NotFound(Exception):
        errno = 2003
        msg = "SQL compilation error: Database 'NEWDB' does not exist or not authorized."

    class BadCur:
        description = None
        def execute(self, *a, **k): raise NotFound()
        def close(self): pass

    class BadConn:
        def cursor(self): return BadCur()
        def close(self): pass

    svc = SnowflakeService(load_settings(env={"SNOWFLAKE_CONNECTION_NAME": "x"}, load_dotenv_file=False),
                           connect_fn=lambda **kw: BadConn())
    assert find_foreign_objects(svc, "NEWDB") == []        # 01 may proceed and create it


def test_timestamp_defaults_match_column_type():
    """Regression: Snowflake rejected 'TIMESTAMP_NTZ DEFAULT CURRENT_TIMESTAMP()' (that is LTZ)
    with 'Default value data type does not match data type for column' on the first live run."""
    for s in load_script("01", SQL_DIR):
        if s.verb != "CREATE":
            continue
        for line in s.text.splitlines():
            if "TIMESTAMP_NTZ" in line.upper() and "DEFAULT" in line.upper():
                assert "SYSDATE()" in line.upper(), line
                assert "CURRENT_TIMESTAMP" not in line.upper(), line
