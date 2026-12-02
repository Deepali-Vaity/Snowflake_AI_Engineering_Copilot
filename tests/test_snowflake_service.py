"""Snowflake service tests use a fake connector; no network or credentials involved."""
import pytest

from config.settings import load_settings
from copilot.services.snowflake_service import (
    CAT_CONFIG, CAT_CONNECTION, CAT_TIMEOUT, CAT_VALIDATION, SnowflakeService,
    SnowflakeServiceError, classify_exception,
)


class FakeCursor:
    def __init__(self, conn):
        self.conn, self.closed, self.description = conn, False, (("N",), ("V",))

    def execute(self, sql, params=None, timeout=None):
        self.conn.executed.append((sql, params, timeout))
        if self.conn.raise_on_execute:
            raise self.conn.raise_on_execute

    def fetchmany(self, n):
        self.conn.fetch_n = n
        return [(i, f"v{i}") for i in range(min(n, self.conn.available))]

    def fetchone(self):
        return ("8.0", "USR", "ROLE", "WH", "DB", "SCH")

    def close(self):
        self.closed = True


class FakeConn:
    def __init__(self, available=10, raise_on_execute=None):
        self.available, self.raise_on_execute = available, raise_on_execute
        self.executed, self.closed, self.cursors = [], False, []

    def cursor(self):
        c = FakeCursor(self)
        self.cursors.append(c)
        return c

    def close(self):
        self.closed = True


def make(conn=None, env=None, connect_error=None):
    if env is None:
        env = {"SNOWFLAKE_ACCOUNT": "a", "SNOWFLAKE_USER": "u", "SNOWFLAKE_PASSWORD": "pw",
               "COPILOT_MAX_RESULT_ROWS": "5", "COPILOT_QUERY_TIMEOUT_SECONDS": "20"}
    seen = {}

    def connect_fn(**kw):
        seen.update(kw)
        if connect_error:
            raise connect_error
        return conn

    svc = SnowflakeService(load_settings(env=env, load_dotenv_file=False), connect_fn=connect_fn)
    return svc, seen


def test_not_configured_gives_configuration_error():
    svc, _ = make(env={})
    assert not svc.is_configured
    with pytest.raises(SnowflakeServiceError) as ei:
        svc.create_connection()
    assert ei.value.error_category == CAT_CONFIG
    status = svc.test_connection()
    assert not status.ok and status.error_category == CAT_CONFIG


def test_connect_kwargs_set_timeouts_and_session_params():
    conn = FakeConn()
    svc, seen = make(conn)
    svc.test_connection()
    assert seen["session_parameters"]["STATEMENT_TIMEOUT_IN_SECONDS"] == 20
    assert seen["login_timeout"] == 20
    assert seen["account"] == "a"


def test_test_connection_ok_closes_connection_and_cursor():
    conn = FakeConn()
    svc, _ = make(conn)
    status = svc.test_connection()
    assert status.ok and status.details["user"] == "USR"
    assert conn.closed and all(c.closed for c in conn.cursors)
    assert "pw" not in repr(status)


def test_connect_failure_categorised_without_secret():
    class OperationalError(Exception):
        errno = 250001
        msg = "Failed to connect to DB"

    svc, _ = make(connect_error=OperationalError())
    status = svc.test_connection()
    assert not status.ok and status.error_category == CAT_CONNECTION
    assert "pw" not in status.message


def test_select_row_limit_and_truncation_flag():
    conn = FakeConn(available=50)
    svc, _ = make(conn)
    res = svc.execute_select("select * from t")
    assert res.row_count == 5 and res.truncated and res.max_rows == 5
    assert conn.fetch_n == 6  # limit + 1 to detect truncation
    assert conn.closed


def test_select_under_limit_not_truncated_and_timeout_passed():
    conn = FakeConn(available=3)
    svc, _ = make(conn)
    res = svc.execute_select("select 1", max_rows=100, timeout_seconds=500)
    assert res.row_count == 3 and not res.truncated
    assert res.max_rows == 5  # caller cannot exceed configured cap
    assert conn.executed[0][2] == 20  # timeout also capped at configured value


@pytest.mark.parametrize("sql", ["drop table t", "insert into t values (1)",
                                 "select 1; select 2", "select * from"])
def test_non_select_never_reaches_snowflake(sql):
    conn = FakeConn()
    svc, seen = make(conn)
    with pytest.raises(SnowflakeServiceError) as ei:
        svc.execute_select(sql)
    assert ei.value.error_category == CAT_VALIDATION
    assert conn.executed == [] and seen == {}  # not even connected


def test_query_error_closes_connection_and_is_classified():
    class ProgrammingError(Exception):
        errno = 604
        msg = "Statement reached its statement or warehouse timeout"

    conn = FakeConn(raise_on_execute=ProgrammingError())
    svc, _ = make(conn)
    with pytest.raises(SnowflakeServiceError) as ei:
        svc.execute_select("select 1")
    assert ei.value.error_category == CAT_TIMEOUT
    assert conn.closed


def test_classify_unknown_exception():
    err = classify_exception(RuntimeError("boom"))
    assert err.error_category == "other"


def test_metadata_uses_quoted_identifiers_and_bind_params():
    conn = FakeConn(available=2)
    svc, _ = make(conn)
    svc.list_tables('my"db', "PUBLIC")
    sql, params, _ = conn.executed[0]
    assert '"my""db".INFORMATION_SCHEMA.TABLES' in sql
    assert params == ("PUBLIC",)


def test_login_404_points_at_the_account_identifier():
    class OperationalError(Exception):
        errno = 250001
        msg = ("Failed to login: Invalid Snowflake response. Snowflake responded with error status: "
               "404 Not Found, message: Unexpected response, body length 14838.")

    err = classify_exception(OperationalError())
    assert err.error_category == CAT_CONNECTION
    assert "404 Not Found" in err.message                              # exact Snowflake text kept
    assert "SNOWFLAKE_ACCOUNT" in err.message and "ORGNAME-ACCOUNTNAME" in err.message
    other = classify_exception(type("OperationalError", (Exception,), {"errno": 250001, "msg": "Failed to connect to DB"})())
    assert "HINT" not in other.message                                  # only for the 404 case


# ------------------------------------------------- error labelling and role warning
def _exc(errno, msg):
    class ProgrammingError(Exception):
        pass
    e = ProgrammingError()
    e.errno, e.msg = errno, msg
    return e


def test_missing_object_is_not_labelled_as_permission():
    err = classify_exception(_exc(2003, "Object 'X' does not exist or not authorized."))
    assert err.error_category == "not_found"
    assert "not found, or not visible" in err.message.lower()
    assert "does not exist or not authorized" in err.message          # exact Snowflake text preserved


@pytest.mark.parametrize("errno,msg", [
    (2003, "SQL access control error: Insufficient privileges to operate on database 'X'"),
    (3001, "Insufficient privileges to operate on table 'T'"),
])
def test_real_privilege_errors_stay_permission(errno, msg):
    assert classify_exception(_exc(errno, msg)).error_category == "permission"


@pytest.mark.parametrize("role,warn", [("ACCOUNTADMIN", True), ("accountadmin", True), ("SECURITYADMIN", True),
                                       ("SYSADMIN", False), ("COPILOT_SANDBOX", False), (None, False), ("-", False)])
def test_privileged_role_warning(role, warn):
    from copilot.services.snowflake_service import privileged_role_warning
    assert bool(privileged_role_warning(role)) is warn


# ------------------------------------------------- a named role must be the only privilege source
def test_named_role_disables_secondary_roles_before_any_query():
    conn = FakeConn()
    env = {"SNOWFLAKE_ACCOUNT": "a", "SNOWFLAKE_USER": "u", "SNOWFLAKE_PASSWORD": "pw",
           "SNOWFLAKE_ROLE": "COPILOT_SANDBOX"}
    svc, seen = make(conn, env=env)
    svc.test_connection()
    assert seen["role"] == "COPILOT_SANDBOX"
    assert conn.executed[0][0] == "USE SECONDARY ROLES NONE"      # first statement of the session
    assert conn.closed


def test_no_role_configured_leaves_session_defaults_alone():
    conn = FakeConn()
    svc, _ = make(conn)                                            # default test env has no role
    svc.test_connection()
    assert all("SECONDARY" not in sql for sql, _, _ in conn.executed)


def test_failure_to_drop_secondary_roles_closes_connection_and_fails():
    class ProgrammingError(Exception):
        errno, msg = 1003, "SQL compilation error: syntax error"

    conn = FakeConn(raise_on_execute=ProgrammingError())
    env = {"SNOWFLAKE_ACCOUNT": "a", "SNOWFLAKE_USER": "u", "SNOWFLAKE_PASSWORD": "pw", "SNOWFLAKE_ROLE": "R"}
    svc, _ = make(conn, env=env)
    status = svc.test_connection()
    assert not status.ok and conn.closed                           # never continues with extra privileges
