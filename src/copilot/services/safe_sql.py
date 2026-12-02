"""AST-based read-only SQL guard. A second, independent layer on top of ``sql_validator.validate_sql``.

Rules (all decided from the SQLGlot syntax tree, not from keyword search):
  * exactly one statement, and it must be a query (SELECT / set operation / WITH ... SELECT);
  * no DML, DDL, command, transaction, grant, or session statement anywhere in the tree (including inside CTEs and subqueries);
  * no call to a Snowflake system function that changes state (abort/cancel/set/enable/...).
Limits: a user-defined function or stored procedure that has side effects cannot be recognised from SQL text. The real control
for that is the Snowflake role the application connects with (see docs/SECURITY.md).
"""
from __future__ import annotations

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError


class SQLValidationError(ValueError):
    pass


FORBIDDEN_NODES = tuple(getattr(exp, n) for n in (
    "Insert", "Update", "Delete", "Merge", "Create", "Drop", "Alter", "Command", "TruncateTable", "Grant", "Revoke", "Use", "Set",
    "Transaction", "Commit", "Rollback", "Copy", "LoadData", "Analyze", "Pragma", "Into", "Put", "Get", "Execute", "Undrop")
    if hasattr(exp, n))
_SYSTEM_PREFIXES = ("SYSTEM$ABORT", "SYSTEM$CANCEL", "SYSTEM$SET", "SYSTEM$UNSET", "SYSTEM$ENABLE", "SYSTEM$DISABLE", "SYSTEM$START",
                    "SYSTEM$STOP", "SYSTEM$ADD", "SYSTEM$REMOVE", "SYSTEM$CREATE", "SYSTEM$DROP", "SYSTEM$ERASE", "SYSTEM$LINK",
                    "SYSTEM$PIPE_FORCE", "SYSTEM$GLOBAL_ACCOUNT_SET", "SYSTEM$REVOKE", "SYSTEM$MIGRATE", "SYSTEM$RESTORE",
                    "SYSTEM$FINISH", "SYSTEM$BLOCK", "SYSTEM$UNBLOCK", "SYSTEM$UPDATE", "SYSTEM$ALLOWLIST_PRIVATELINK_ACTION")


def _function_name(node) -> str:
    try:
        return (node.name if isinstance(node, exp.Anonymous) else node.sql_name()).upper()
    except Exception:       # noqa: BLE001
        return ""


def validate_read_only_sql(sql: str) -> bool:
    """Return True for exactly one read-only query, otherwise raise ``SQLValidationError`` with the reason."""
    if not isinstance(sql, str) or not sql.strip():
        raise SQLValidationError("SQL cannot be empty.")
    try:
        statements = [s for s in sqlglot.parse(sql, read="snowflake") if s is not None and not isinstance(s, exp.Semicolon)]
    except (SqlglotError, RecursionError) as exc:
        raise SQLValidationError(f"SQL parsing failed: {(str(exc).splitlines() or ['error'])[0][:200]}") from exc
    if not statements:
        raise SQLValidationError("No SQL statement found (comments only?).")
    if len(statements) != 1:
        raise SQLValidationError("Only one SQL statement is permitted.")
    stmt = statements[0]
    if not isinstance(stmt, exp.Query):
        raise SQLValidationError(f"Only read-only SELECT queries are permitted (found {type(stmt).__name__.upper()}).")
    for node in stmt.walk():
        n = node[0] if isinstance(node, tuple) else node
        if isinstance(n, FORBIDDEN_NODES):
            raise SQLValidationError(f"Forbidden SQL operation: {type(n).__name__}")
        if isinstance(n, exp.Func) and _function_name(n).startswith(_SYSTEM_PREFIXES):
            raise SQLValidationError(f"Forbidden state-changing function: {_function_name(n)}")
    return True


def is_read_only(sql: str) -> bool:
    try:
        return validate_read_only_sql(sql)
    except SQLValidationError:
        return False
