"""SQL validation using SQLGlot (Snowflake dialect).

A statement is *execution eligible* only if it parses cleanly, is exactly one
statement, is a read-only query (SELECT / set operation / subquery), and its
syntax tree contains no DDL, DML or command nodes. This is a defence-in-depth
check; Snowflake role privileges remain the authoritative control.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError

DIALECT = "snowflake"

CAT_SELECT = "SELECT"
CAT_DML = "DML"
CAT_DDL = "DDL"
CAT_OTHER = "OTHER"
CAT_UNKNOWN = "UNKNOWN"

# Node types that must never appear anywhere in an executable statement.
_DML_TYPES = tuple(getattr(exp, n) for n in ("Insert", "Update", "Delete", "Merge") if hasattr(exp, n))
_DDL_TYPES = tuple(getattr(exp, n) for n in
                   ("Create", "Drop", "Alter", "TruncateTable", "Comment", "AlterRename",
                    "RenameColumn", "Undrop") if hasattr(exp, n))
_OTHER_BLOCKED = tuple(getattr(exp, n) for n in
                       ("Command", "Copy", "Grant", "Revoke", "Use", "Set", "Transaction", "Commit",
                        "Rollback", "Put", "Get", "Execute", "Show", "Describe", "Pragma",
                        "LoadData") if hasattr(exp, n))
_ALLOWED_ROOTS = tuple(getattr(exp, n) for n in ("Select", "SetOperation", "Subquery") if hasattr(exp, n))


class _QuietSqlglot(logging.Filter):
    """SQLGlot logs a warning when it falls back to Command parsing; we report it ourselves."""

    def filter(self, record: logging.LogRecord) -> bool:
        return False


@dataclass(frozen=True)
class ValidationResult:
    is_valid_syntax: bool
    is_executable: bool
    statement_count: int = 0
    category: str = CAT_UNKNOWN
    errors: tuple = field(default_factory=tuple)

    @property
    def message(self) -> str:
        if self.is_executable:
            return "Valid single SELECT statement; eligible for execution."
        return "; ".join(self.errors) if self.errors else "Not eligible for execution."


def _classify(node) -> str:
    if isinstance(node, _DML_TYPES):
        return CAT_DML
    if isinstance(node, _DDL_TYPES):
        return CAT_DDL
    if isinstance(node, _OTHER_BLOCKED):
        return CAT_OTHER
    if isinstance(node, _ALLOWED_ROOTS):
        return CAT_SELECT
    return CAT_OTHER


def _parse(sql: str):
    sg_logger = logging.getLogger("sqlglot")
    flt = _QuietSqlglot()
    sg_logger.addFilter(flt)
    try:
        return sqlglot.parse(sql, read=DIALECT)
    finally:
        sg_logger.removeFilter(flt)


def _real_statements(parsed) -> list:
    """Drop empty entries AND the phantom ``Semicolon`` node SQLGlot emits for a comment that follows a semicolon
    (``SELECT 1; -- note`` would otherwise count as two statements)."""
    return [s for s in parsed if s is not None and not isinstance(s, exp.Semicolon)]


def parse_statements(sql: str) -> list:
    """Parse with the Snowflake dialect, silencing SQLGlot's own warnings. Raises SqlglotError on bad syntax.
    Returns the real statements (ASTs); comments and stray semicolons do not count."""
    return _real_statements(_parse(sql))


def validate_sql(sql) -> ValidationResult:
    """Validate ``sql``. Never raises for bad input; returns a ValidationResult."""
    if sql is None or not isinstance(sql, str) or not sql.strip():
        return ValidationResult(False, False, 0, CAT_UNKNOWN, ("SQL is empty.",))

    try:
        parsed = _parse(sql)
    except SqlglotError as exc:
        first_line = str(exc).strip().splitlines()[0] if str(exc).strip() else "unknown parse error"
        return ValidationResult(False, False, 0, CAT_UNKNOWN,
                                (f"Syntax error: {first_line}",))
    except Exception as exc:  # defensive: parser bug must not crash the UI
        return ValidationResult(False, False, 0, CAT_UNKNOWN,
                                (f"Unable to parse SQL ({type(exc).__name__}).",))

    statements = _real_statements(parsed)
    if not statements:
        return ValidationResult(False, False, 0, CAT_UNKNOWN,
                                ("No SQL statement found (comments only?).",))

    errors = []
    count = len(statements)
    if count > 1:
        errors.append(f"Multiple statements are not allowed ({count} found); submit exactly one.")

    # Category of the first statement drives the headline; all are checked for blocked nodes.
    categories = [_classify(s) for s in statements]
    category = categories[0] if count == 1 else next(
        (c for c in categories if c != CAT_SELECT), categories[0])

    for stmt, cat in zip(statements, categories):
        if cat == CAT_DML:
            errors.append("DML statements (INSERT/UPDATE/DELETE/MERGE) are not allowed.")
        elif cat == CAT_DDL:
            errors.append("DDL statements (CREATE/DROP/ALTER/TRUNCATE) are not allowed.")
        elif cat == CAT_OTHER:
            errors.append(f"Only SELECT statements are allowed; found {type(stmt).__name__.upper()}.")
        else:
            # Root is a query; make sure nothing mutating is nested inside it.
            nested = stmt.find(*(_DML_TYPES + _DDL_TYPES + _OTHER_BLOCKED))
            if nested is not None:
                category = CAT_DML if isinstance(nested, _DML_TYPES) else (
                    CAT_DDL if isinstance(nested, _DDL_TYPES) else CAT_OTHER)
                errors.append(f"Nested {type(nested).__name__.upper()} is not allowed in a query.")
            from copilot.services.safe_sql import _SYSTEM_PREFIXES, _function_name   # state-changing SYSTEM$ functions
            bad_fn = next((_function_name(n) for n in stmt.find_all(exp.Func) if _function_name(n).startswith(_SYSTEM_PREFIXES)), None)
            if bad_fn:
                category = CAT_OTHER
                errors.append(f"The state-changing function {bad_fn} is not allowed.")

    # de-duplicate while preserving order
    errors = tuple(dict.fromkeys(errors))
    executable = not errors and count == 1 and category == CAT_SELECT
    return ValidationResult(True, executable, count, category, errors)


class SqlValidator:
    """Thin object wrapper so the validator can be injected into other services."""

    dialect = DIALECT

    def validate(self, sql) -> ValidationResult:
        return validate_sql(sql)

    def ensure_executable(self, sql: str) -> ValidationResult:
        result = validate_sql(sql)
        if not result.is_executable:
            raise SqlValidationError(result)
        return result


class SqlValidationError(ValueError):
    def __init__(self, result: ValidationResult):
        super().__init__(result.message)
        self.result = result
