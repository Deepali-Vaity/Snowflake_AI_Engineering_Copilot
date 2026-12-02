"""EXPLAIN plans, query ids, result-cache control and query history. Fake Snowflake only; nothing is invented."""
import pytest

from config.settings import load_settings
from copilot.services.query_history_service import COLUMNS, QueryHistoryService, summarize
from copilot.services.snowflake_service import QUERY_TAG, SnowflakeService, SnowflakeServiceError
from tests.fake_snowflake import DEFAULT_PLAN, FakeConn

ENV = {"SNOWFLAKE_ACCOUNT": "a", "SNOWFLAKE_USER": "u", "SNOWFLAKE_PASSWORD": "pw", "SNOWFLAKE_ROLE": "R"}
SELECT = "SELECT ALERT_ID FROM RAW.CUSTOMER_ALERT WHERE ALERT_ID > 1"


def build(**kw):
    conn = FakeConn(**kw)
    seen = []

    def connect_fn(**k):
        seen.append(k)
        return conn

    return SnowflakeService(load_settings(env=ENV, load_dotenv_file=False), connect_fn=connect_fn), conn, seen


# ----------------------------------------------------------------- query id
def test_executed_select_returns_the_query_id_snowflake_assigned():
    sf, conn, _ = build()
    res = sf.execute_select(SELECT)
    assert res.query_id and res.query_id in conn.qids and conn.qids[res.query_id] == SELECT


def test_two_runs_get_two_different_ids():
    sf, _, _ = build()
    assert sf.execute_select(SELECT).query_id != sf.execute_select(SELECT).query_id


def test_a_connector_without_sfqid_yields_an_empty_id_not_a_made_up_one():
    class Cur:
        description = (("X",),)
        def execute(self, *a, **k): pass
        def fetchmany(self, n): return [(1,)]
        def close(self): pass

    class Conn:
        def cursor(self): return Cur()
        def close(self): pass

    sf = SnowflakeService(load_settings(env=ENV, load_dotenv_file=False), connect_fn=lambda **k: Conn())
    assert sf.execute_select(SELECT).query_id == ""


# ----------------------------------------------------------- result cache control
def test_result_cache_stays_on_by_default_and_is_switched_off_by_a_session_parameter():
    sf, conn, seen = build()
    sf.execute_select(SELECT)
    assert "USE_CACHED_RESULT" not in seen[-1]["session_parameters"]
    sf.execute_select(SELECT, use_cached_result=False, query_tag_suffix="benchmark:original")
    sp = seen[-1]["session_parameters"]
    assert sp["USE_CACHED_RESULT"] is False and sp["QUERY_TAG"] == f"{QUERY_TAG}:benchmark:original"
    assert sp["STATEMENT_TIMEOUT_IN_SECONDS"] == 60                       # guardrails are kept
    assert not any("USE_CACHED_RESULT" in s.upper() for s in conn.statements)   # set at connect time, no extra statement


def test_cache_control_is_not_leaked_into_other_connections():
    sf, _, seen = build()
    sf.execute_select(SELECT, use_cached_result=False)
    sf.test_connection()
    assert "USE_CACHED_RESULT" not in seen[-1]["session_parameters"]


# ------------------------------------------------------------------ explain_plan
def test_explain_plan_returns_snowflakes_rows_and_stats_untouched():
    sf, conn, _ = build()
    plan = sf.explain_plan(SELECT + ";")
    assert plan.ok and conn.statements[-1] == "EXPLAIN USING TABULAR " + SELECT          # trailing semicolon stripped
    assert plan.global_stats == {"partitionsTotal": 2, "partitionsAssigned": 2, "bytesAssigned": 463872}
    assert [s["objects"] for s in plan.scans] == ["DB.RAW.CUSTOMER", "DB.RAW.CUSTOMER_ALERT"]
    assert plan.scans[0]["bytesAssigned"] == 75264 and len(plan.rows) == len(DEFAULT_PLAN)
    assert "GlobalStats: partitionsTotal=2 partitionsAssigned=2 bytesAssigned=463872" in plan.text
    assert "TableScan DB.RAW.CUSTOMER C" in plan.text and "bytesAssigned=75264" in plan.text


def test_a_plan_without_stats_reports_none_not_zero():
    sf, _, _ = build(plan_rows=[{"step": 1, "id": 0, "operation": "Result", "expressions": "1"}])
    plan = sf.explain_plan("SELECT 1")
    assert plan.ok and plan.global_stats == {} and plan.scans == ()


@pytest.mark.parametrize("sql", ["DROP TABLE RAW.PRODUCT", "SELECT 1; SELECT 2", "INSERT INTO T SELECT 1", "", "SELEC"])
def test_only_a_single_select_is_ever_explained(sql):
    sf, conn, _ = build()
    with pytest.raises(SnowflakeServiceError):
        sf.explain_plan(sql)
    assert conn.statements == []


def test_explain_failure_is_returned_with_the_exact_message():
    class ProgrammingError(Exception):
        errno, msg = 904, "SQL compilation error: invalid identifier 'NOPE'"

    sf, _, _ = build(fail_on={"EXPLAIN": ProgrammingError()})
    plan = sf.explain_plan(SELECT)
    assert not plan.ok and plan.error_category == "query" and "invalid identifier 'NOPE'" in plan.message and plan.rows == ()


# ------------------------------------------------------------------ query history
def history_service(**kw):
    sf, conn, seen = build(**kw)
    return QueryHistoryService(sf), sf, conn, seen


FIELDS = {"TOTAL_ELAPSED_TIME": 812, "COMPILATION_TIME": 40, "EXECUTION_TIME": 760, "BYTES_SCANNED": 463872,
          "ROWS_PRODUCED": 3, "QUEUED_PROVISIONING_TIME": 5, "QUEUED_OVERLOAD_TIME": 7, "WAREHOUSE_NAME": "AI_WH",
          "WAREHOUSE_SIZE": "X-Small", "QUERY_TAG": QUERY_TAG, "START_TIME": "2026-12-01 10:00:00"}


def test_profiles_report_exactly_what_snowflake_returned():
    hs, sf, conn, _ = history_service(history=lambda qid: FIELDS)
    qid = sf.execute_select(SELECT).query_id
    res = hs.profiles([qid])
    p = res.profiles[qid]
    assert res.ok and res.missing == ()
    assert (p.total_elapsed_ms, p.compilation_ms, p.execution_ms, p.bytes_scanned, p.rows_produced) == (812, 40, 760, 463872, 3)
    assert p.queued_ms == 12 and p.warehouse_name == "AI_WH" and p.warehouse_size == "X-Small" and p.status == "SUCCESS"
    assert not p.possibly_cached


def test_a_figure_snowflake_did_not_report_stays_none_never_zero():
    hs, sf, _, _ = history_service(history=lambda qid: {"TOTAL_ELAPSED_TIME": 44, "BYTES_SCANNED": None})
    qid = sf.execute_select(SELECT).query_id
    p = hs.profiles([qid]).profiles[qid]
    assert p.bytes_scanned is None and p.execution_ms is None and p.queued_ms is None and p.warehouse_size == ""
    s = summarize([p.bytes_scanned, p.execution_ms])
    assert s.n == 0 and s.median is None


def test_ids_snowflake_does_not_return_are_reported_missing():
    hs, sf, _, _ = history_service(history=lambda qid: None)
    qid = sf.execute_select(SELECT).query_id
    res = hs.profiles([qid, "ffffffff-ffff-ffff-ffff-ffffffffffff"])
    assert res.ok and res.profiles == {} and set(res.missing) == {qid, "ffffffff-ffff-ffff-ffff-ffffffffffff"}


def test_history_uses_information_schema_only_and_binds_the_ids():
    hs, sf, conn, _ = history_service(history=lambda qid: FIELDS)
    qid = sf.execute_select(SELECT).query_id
    hs.profiles([qid])
    sql, params = conn.log[-1]
    assert "TABLE(INFORMATION_SCHEMA.QUERY_HISTORY(" in sql and "ACCOUNT_USAGE" not in sql.upper()
    assert qid not in sql and params == (qid,) and "IN (%s)" in sql
    assert all(c in sql for c in COLUMNS)


def test_empty_id_list_sends_nothing():
    hs, _, conn, _ = history_service()
    assert hs.profiles([]).ok and hs.profiles(["", None]).ok and conn.statements == []


def test_a_cache_hit_signature_is_recognised():
    hs, sf, _, _ = history_service(history=lambda qid: {"TOTAL_ELAPSED_TIME": 44, "COMPILATION_TIME": 43, "EXECUTION_TIME": 1,
                                                       "BYTES_SCANNED": 0, "ROWS_PRODUCED": 3})
    qid = sf.execute_select(SELECT).query_id
    assert hs.profiles([qid]).profiles[qid].possibly_cached is True


def test_history_access_failure_is_reported_exactly_not_hidden():
    class ProgrammingError(Exception):
        errno, msg = 3001, "SQL access control error: Insufficient privileges to operate on query history"

    hs, sf, _, _ = history_service(fail_on={"QUERY_HISTORY": ProgrammingError()})
    res = hs.profiles(["x"])
    assert not res.ok and res.error_category == "permission" and "Insufficient privileges" in res.message and res.profiles == {}


def test_recent_queries_filter_by_this_apps_tag_with_bound_values():
    hs, sf, conn, _ = history_service(history=lambda qid: FIELDS)
    sf.execute_select(SELECT)
    res = hs.recent(limit=5)
    sql, params = conn.log[-1]
    assert res.ok and len(res.profiles) == 1 and params == (QUERY_TAG + "%",)
    assert "LIMIT 5" in sql and "QUERY_TAG LIKE %s" in sql and QUERY_TAG not in sql


def test_summaries_use_the_median_min_max_of_real_values_only():
    s = summarize([100, None, 300, 200])
    assert (s.n, s.median, s.minimum, s.maximum) == (3, 200.0, 100.0, 300.0)
    assert summarize([]).median is None


def test_no_ai_or_network_dependency():
    import inspect
    from copilot.services import query_history_service
    src = inspect.getsource(query_history_service)
    for banned in ("anthropic", "import requests", "https://", "ACCOUNT_USAGE\\."):
        assert banned not in src.replace("ACCOUNT_USAGE`", "")
