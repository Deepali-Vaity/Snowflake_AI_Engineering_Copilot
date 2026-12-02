"""Snowflake connection, metadata and guarded SELECT execution.

Design notes
- One short-lived connection per operation, always closed in ``finally``.
- User-supplied SQL must pass ``SqlValidator`` (single read-only SELECT) first.
- Server-side statement timeout is set on the session and on the cursor.
- Results are capped: at most ``max_rows`` rows are fetched; ``truncated`` says if more existed.
- Passwords are never logged, returned or placed in exception text.
"""
from __future__ import annotations

import logging
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

from config.settings import Settings
from copilot.services.sql_validator import SqlValidationError, SqlValidator
from copilot.utils.validators import quote_identifier

logger = logging.getLogger(__name__)

QUERY_TAG = "snowflake-ai-engineering-copilot"
METADATA_MAX_ROWS = 10_000

CAT_CONFIG = "configuration"
CAT_CONNECTION = "connection"
CAT_AUTH = "authentication"
CAT_TIMEOUT = "timeout"
CAT_QUERY = "query"
CAT_PERMISSION = "permission"
CAT_NOT_FOUND = "not_found"
CAT_VALIDATION = "validation"
CAT_OTHER = "other"

# Roles that can do everything. Using one for routine work is discouraged.
HIGH_PRIVILEGE_ROLES = ("ACCOUNTADMIN", "SECURITYADMIN", "ORGADMIN")


def privileged_role_warning(role) -> str:
    """Return a warning if ``role`` is a high-privilege admin role, else an empty string."""
    if role and str(role).strip().upper() in HIGH_PRIVILEGE_ROLES:
        return (f"The session is using the {str(role).upper()} role. This app never needs it; use a "
                f"sandbox role that owns only the sample database (see docs/SNOWFLAKE_DATA_FOUNDATION.md).")
    return ""


class SnowflakeServiceError(Exception):
    """Service-level error carrying a non-sensitive category for auditing."""

    def __init__(self, category: str, message: str):
        super().__init__(message)
        self.error_category = category
        self.message = message


@dataclass(frozen=True)
class ConnectionStatus:
    ok: bool
    message: str
    error_category: str = "none"
    duration_ms: float = 0.0
    details: dict = field(default_factory=dict)


@dataclass(frozen=True)
class MetaResult:
    columns: tuple
    rows: tuple
    truncated: bool = False


@dataclass(frozen=True)
class ExplainResult:
    ok: bool
    plan_text: str = ""
    error_category: str = "none"
    message: str = ""
    duration_ms: float = 0.0


@dataclass(frozen=True)
class ExplainPlan:
    """Snowflake's EXPLAIN (tabular) for a query that was COMPILED but not run. Every number is exactly what Snowflake
    returned; they are compile-time plan estimates (partitions/bytes the plan intends to read), NOT measured execution."""
    ok: bool
    rows: tuple = ()               # one dict per plan row, keys as returned by Snowflake
    global_stats: dict = field(default_factory=dict)
    scans: tuple = ()              # the TableScan rows
    error_category: str = "none"
    message: str = ""
    duration_ms: float = 0.0

    @property
    def text(self) -> str:
        lines = []
        for r in self.rows:
            op = r.get("operation")
            if op == "GlobalStats":
                lines.append(f"GlobalStats: partitionsTotal={r.get('partitionsTotal')} "
                             f"partitionsAssigned={r.get('partitionsAssigned')} bytesAssigned={r.get('bytesAssigned')}")
                continue
            extra = ""
            if op == "TableScan":
                extra = (f" [partitionsTotal={r.get('partitionsTotal')} partitionsAssigned={r.get('partitionsAssigned')} "
                         f"bytesAssigned={r.get('bytesAssigned')}]")
            line = f"{r.get('step')}.{r.get('id')} {op} {r.get('objects') or ''} {r.get('alias') or ''} {r.get('expressions') or ''}{extra}"
            lines.append(" ".join(line.split()))
        return "\n".join(lines)


@dataclass(frozen=True)
class QueryResult:
    columns: tuple
    rows: tuple
    row_count: int
    truncated: bool
    max_rows: int
    duration_ms: float
    query_id: str = ""             # Snowflake's id for this run (cursor.sfqid); the key into query history


def _short(text, limit: int = 300) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _default_connect(**kwargs):
    import snowflake.connector  # imported lazily so tests/UI load without it
    return snowflake.connector.connect(**kwargs)


def classify_exception(exc: Exception) -> SnowflakeServiceError:
    """Map connector exceptions to a SnowflakeServiceError (no secrets in message)."""
    if isinstance(exc, SnowflakeServiceError):
        return exc
    if isinstance(exc, SqlValidationError):
        return SnowflakeServiceError(CAT_VALIDATION, exc.result.message)

    errno = getattr(exc, "errno", None)
    raw = _short(getattr(exc, "msg", None) or str(exc))
    low = raw.lower()
    name = type(exc).__name__

    if errno in (604, 630) or "timeout" in low or "timed out" in low or "cancelled" in low:
        return SnowflakeServiceError(CAT_TIMEOUT, f"Operation timed out or was cancelled. {raw}")
    if errno in (390100, 390101, 390144, 390114, 390201) or "incorrect username or password" in low \
            or name in ("ForbiddenError",):
        return SnowflakeServiceError(CAT_AUTH, f"Authentication failed. {raw}")
    if "insufficient privileges" in low or errno in (3001, 3041):
        return SnowflakeServiceError(CAT_PERMISSION, f"Insufficient privileges. {raw}")
    if errno == 2003 or "does not exist" in low or "not authorized" in low:
        # Snowflake deliberately gives the same text for "missing" and "not visible to this role".
        return SnowflakeServiceError(
            CAT_NOT_FOUND, f"Object not found, or not visible to the current role. {raw}")
    if errno == 250001 or name in ("OperationalError", "InterfaceError") or "failed to connect" in low:
        hint = ""
        if "404" in raw and "not found" in low:
            hint = (" HINT: a 404 at login almost always means SNOWFLAKE_ACCOUNT is wrong or incomplete, because it "
                    "forms the login address. Use the full identifier ORGNAME-ACCOUNTNAME (Snowsight account menu -> "
                    "Copy account identifier), then restart the app.")
        return SnowflakeServiceError(CAT_CONNECTION, f"Could not connect to Snowflake. {raw}{hint}")
    if name in ("ProgrammingError", "DatabaseError"):
        return SnowflakeServiceError(CAT_QUERY, f"Query failed. {raw}")
    return SnowflakeServiceError(CAT_OTHER, f"Unexpected error ({name}). {raw}")


class SnowflakeService:
    def __init__(self, settings: Settings, validator=None, connect_fn=None):
        self._settings = settings
        self._validator = validator or SqlValidator()
        self._connect_fn = connect_fn or _default_connect

    # ---------------------------------------------------------- connection
    @property
    def is_configured(self) -> bool:
        return self._settings.snowflake.is_configured

    def _connect_kwargs(self, session_overrides=None) -> dict:
        s = self._settings
        sf = s.snowflake
        if not sf.is_configured:
            missing = ", ".join(sf.missing_fields()) or "connection settings"
            raise SnowflakeServiceError(CAT_CONFIG, f"Snowflake is not configured. Missing: {missing}.")

        kwargs: dict[str, Any] = {          # mixed value types (ints, a nested dict, strings)
            "login_timeout": s.login_timeout_seconds,
            "network_timeout": s.query_timeout_seconds + 30,
            "session_parameters": {
                "STATEMENT_TIMEOUT_IN_SECONDS": s.query_timeout_seconds,
                "QUERY_TAG": QUERY_TAG,
            },
        }
        if session_overrides:
            kwargs["session_parameters"].update(session_overrides)
        if sf.connection_name:
            kwargs["connection_name"] = sf.connection_name
        else:
            kwargs.update(account=sf.account, user=sf.user, authenticator=sf.authenticator)
            if sf.password:
                kwargs["password"] = sf.password
        for key, value in (("role", sf.role), ("warehouse", sf.warehouse),
                           ("database", sf.database), ("schema", sf.schema)):
            if value:
                kwargs[key] = value
        return kwargs

    def create_connection(self, session_overrides=None):
        kwargs = self._connect_kwargs(session_overrides)
        try:
            conn = self._connect_fn(**kwargs)
        except Exception as exc:
            raise classify_exception(exc) from None  # `from None`: hide kwargs-bearing context
        if self._settings.snowflake.role:
            # A named role must be the ONLY source of privileges. By default Snowflake also activates
            # all of the user's other roles (secondary roles), which would silently re-add e.g.
            # ACCOUNTADMIN's access. This statement only ever reduces privileges.
            try:
                cur = conn.cursor()
                try:
                    cur.execute("USE SECONDARY ROLES NONE")
                finally:
                    cur.close()
            except Exception as exc:
                try:
                    conn.close()
                except Exception:
                    pass
                raise classify_exception(exc) from None
        return conn

    @contextmanager
    def connection(self, session_overrides=None):
        """Yield an open connection and guarantee it is closed. ``session_overrides`` are session PARAMETERS set at
        connect time (for example USE_CACHED_RESULT); no extra statement is sent."""
        conn = self.create_connection(session_overrides)
        try:
            yield conn
        finally:
            try:
                conn.close()
            except Exception:  # closing must never mask the real error
                logger.debug("Error while closing Snowflake connection", exc_info=True)

    # ------------------------------------------------------------- testing
    def test_connection(self) -> ConnectionStatus:
        start = time.perf_counter()
        try:
            with self.connection() as conn:
                cur = conn.cursor()
                try:
                    cur.execute("SELECT CURRENT_VERSION(), CURRENT_USER(), CURRENT_ROLE(), "
                                "CURRENT_WAREHOUSE(), CURRENT_DATABASE(), CURRENT_SCHEMA()")
                    row = cur.fetchone()
                finally:
                    cur.close()
            labels = ("version", "user", "role", "warehouse", "database", "schema")
            details = {k: (v if v is not None else "-") for k, v in zip(labels, row or ())}
            return ConnectionStatus(True, "Connected.", "none",
                                    (time.perf_counter() - start) * 1000, details)
        except Exception as exc:
            err = classify_exception(exc)
            return ConnectionStatus(False, err.message, err.error_category,
                                    (time.perf_counter() - start) * 1000)

    # ------------------------------------------------------------ metadata
    def run_metadata_query(self, sql: str, params=None, max_rows=None, conn=None) -> MetaResult:
        """Run a fixed, internally-built read-only metadata statement (never user SQL).

        Identifiers inside ``sql`` must already be quoted with ``quote_identifier``; values
        go through ``params``. Fetches at most ``max_rows`` (default METADATA_MAX_ROWS) and
        reports whether more rows existed.
        """
        limit = max_rows or METADATA_MAX_ROWS
        try:
            if conn is not None:          # caller owns the connection and closes it
                return self._run_on(conn, sql, params, limit)
            with self.connection() as own:
                return self._run_on(own, sql, params, limit)
        except Exception as exc:
            raise classify_exception(exc) from None

    def _run_on(self, conn, sql: str, params, limit: int) -> MetaResult:
        cur = conn.cursor()
        try:
            cur.execute(sql, params, timeout=self._settings.query_timeout_seconds)
            cols = tuple(d[0] for d in (cur.description or ()))
            fetched = cur.fetchmany(limit + 1)
        finally:
            cur.close()
        return MetaResult(cols, tuple(tuple(r) for r in fetched[:limit]), len(fetched) > limit)

    def _fetch(self, sql: str, params=None) -> tuple:
        res = self.run_metadata_query(sql, params)
        return res.columns, res.rows

    def current_context(self, conn=None) -> dict:
        """Actual session context as reported by Snowflake (values may be None -> '-')."""
        res = self.run_metadata_query(
            "SELECT CURRENT_ACCOUNT(), CURRENT_ROLE(), CURRENT_WAREHOUSE(), "
            "CURRENT_DATABASE(), CURRENT_SCHEMA(), CURRENT_VERSION()", conn=conn)
        labels = ("account", "role", "warehouse", "database", "schema", "version")
        row = res.rows[0] if res.rows else ()
        return {k: (v if v is not None else "-") for k, v in zip(labels, row)}

    def list_databases(self, conn=None) -> list:
        res = self.run_metadata_query("SHOW DATABASES", conn=conn)
        cols, rows = res.columns, res.rows
        lowered = [c.lower() for c in cols]
        if "name" not in lowered:
            raise SnowflakeServiceError(CAT_OTHER, "SHOW DATABASES returned no 'name' column.")
        idx = lowered.index("name")
        return sorted(r[idx] for r in rows)

    def list_schemas(self, database: str) -> list:
        db = quote_identifier(database)
        _, rows = self._fetch(f"SELECT SCHEMA_NAME FROM {db}.INFORMATION_SCHEMA.SCHEMATA "
                              f"ORDER BY SCHEMA_NAME")
        return [r[0] for r in rows]

    def list_tables(self, database: str, schema: str) -> list:
        db = quote_identifier(database)
        _, rows = self._fetch(
            f"SELECT TABLE_NAME, TABLE_TYPE FROM {db}.INFORMATION_SCHEMA.TABLES "
            f"WHERE TABLE_SCHEMA = %s ORDER BY TABLE_NAME", (schema,))
        return [{"name": r[0], "type": r[1]} for r in rows]

    def get_columns(self, database: str, schema: str, table: str) -> list:
        db = quote_identifier(database)
        _, rows = self._fetch(
            f"SELECT COLUMN_NAME, DATA_TYPE, IS_NULLABLE, ORDINAL_POSITION "
            f"FROM {db}.INFORMATION_SCHEMA.COLUMNS "
            f"WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s ORDER BY ORDINAL_POSITION",
            (schema, table))
        return [{"name": r[0], "data_type": r[1], "nullable": r[2] == "YES", "position": r[3]}
                for r in rows]

    # ------------------------------------------------------------- queries
    def execute_select(self, sql: str, max_rows=None, timeout_seconds=None, use_cached_result: bool = True,
                       query_tag_suffix: str = "") -> QueryResult:
        """Validate then execute a single SELECT with timeout and row cap.

        ``use_cached_result=False`` disables Snowflake's result cache for this connection, which is required for an
        honest timing measurement (a cache hit returns in milliseconds with 0 bytes scanned)."""
        try:
            self._validator.ensure_executable(sql)
        except SqlValidationError as exc:
            raise classify_exception(exc) from None

        limit = max_rows if max_rows is not None else self._settings.max_result_rows
        limit = max(1, min(int(limit), self._settings.max_result_rows))
        timeout = timeout_seconds if timeout_seconds is not None else self._settings.query_timeout_seconds
        timeout = max(1, min(int(timeout), self._settings.query_timeout_seconds))

        overrides = {}
        if not use_cached_result:
            overrides["USE_CACHED_RESULT"] = False
        if query_tag_suffix:
            overrides["QUERY_TAG"] = f"{QUERY_TAG}:{query_tag_suffix}"[:2000]
        start = time.perf_counter()
        try:
            with self.connection(overrides or None) as conn:
                cur = conn.cursor()
                try:
                    cur.execute(sql, timeout=timeout)
                    columns = tuple(d[0] for d in (cur.description or ()))
                    fetched = cur.fetchmany(limit + 1)  # +1 detects truncation
                    query_id = str(getattr(cur, "sfqid", "") or "")
                finally:
                    cur.close()
        except Exception as exc:
            raise classify_exception(exc) from None

        truncated = len(fetched) > limit
        rows = tuple(tuple(r) for r in fetched[:limit])
        return QueryResult(columns, rows, len(rows), truncated, limit,
                           (time.perf_counter() - start) * 1000, query_id)

    # ------------------------------------------------------------- explain
    def explain_select(self, sql: str) -> ExplainResult:
        """Ask Snowflake to COMPILE an approved single SELECT (EXPLAIN USING TEXT) without running it.

        Only a statement that already passed the single-read-only-SELECT validation is ever sent, so this
        cannot touch data. A compile error (unknown column, ambiguous name, ...) is returned verbatim.
        """
        try:
            self._validator.ensure_executable(sql)
        except SqlValidationError as exc:
            raise classify_exception(exc) from None
        start = time.perf_counter()
        text = sql.strip().rstrip(";").strip()
        try:
            res = self.run_metadata_query("EXPLAIN USING TEXT " + text, max_rows=500)
        except SnowflakeServiceError as exc:
            return ExplainResult(False, "", exc.error_category, exc.message, (time.perf_counter() - start) * 1000)
        plan = chr(10).join(str(r[0]) for r in res.rows if r and r[0] is not None)
        return ExplainResult(True, plan, "none", "", (time.perf_counter() - start) * 1000)

    def explain_plan(self, sql: str) -> ExplainPlan:
        """Structured EXPLAIN (USING TABULAR) of an approved single SELECT. Compiles only; nothing is run and no
        figure is added or derived: rows are returned as Snowflake sent them."""
        try:
            self._validator.ensure_executable(sql)
        except SqlValidationError as exc:
            raise classify_exception(exc) from None
        start = time.perf_counter()
        try:
            res = self.run_metadata_query("EXPLAIN USING TABULAR " + sql.strip().rstrip(";").strip(), max_rows=2000)
        except SnowflakeServiceError as exc:
            return ExplainPlan(False, error_category=exc.error_category, message=exc.message,
                               duration_ms=(time.perf_counter() - start) * 1000)
        rows = tuple(dict(zip(res.columns, r)) for r in res.rows)
        stats = next(({k: r.get(k) for k in ("partitionsTotal", "partitionsAssigned", "bytesAssigned")}
                      for r in rows if r.get("operation") == "GlobalStats"), {})
        scans = tuple(r for r in rows if r.get("operation") == "TableScan")
        return ExplainPlan(True, rows, stats, scans, duration_ms=(time.perf_counter() - start) * 1000)
