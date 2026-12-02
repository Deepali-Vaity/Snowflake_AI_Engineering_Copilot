"""Parsing, safety checking and (opt-in) execution of the setup SQL scripts in ``sql/``.

This is deliberately separate from the Streamlit app: the app only ever runs SELECTs through
``SnowflakeService.execute_select``. Setup scripts run only from the CLI with an explicit
``--execute`` flag, under the connection's own role (the scripts never switch roles).
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from pathlib import Path

from copilot.services.snowflake_service import (
    CAT_NOT_FOUND, SnowflakeService, SnowflakeServiceError, classify_exception,
)
from copilot.utils.validators import is_valid_identifier

SAMPLE_MARKER = "COPILOT_SYNTHETIC_SAMPLE"
RESET_PHRASE = "DELETE-SAMPLE-OBJECTS"

SCRIPT_FILES = {
    "01": "01_database_setup.sql",
    "02": "02_sample_data.sql",
    "03": "03_inject_dq_defects.sql",
    "04": "04_verification.sql",
    "05": "05_handoff_artifacts.sql",
    "reset": "99_reset_sample_objects.sql",
}

# (schema, name) of every object the scripts create in the target database.
SAMPLE_OBJECTS = (
    ("RAW", "PRODUCT"), ("RAW", "CUSTOMER"), ("RAW", "CUSTOMER_ALERT"),
    ("STAGING", "STG_CUSTOMER_ALERT"), ("ANALYTICS", "FACT_CUSTOMER_ALERT"),
    ("GOVERNANCE", "DQ_DEFECT_LOG"), ("GOVERNANCE", "SOURCE_TO_TARGET_MAP"),
)

# Steps that must first confirm no look-alike objects (without our marker) already exist.
# 01 is included because CREATE TABLE IF NOT EXISTS would otherwise silently skip a foreign table
# with the same name and leave the wrong structure in place.
PREFLIGHT_STEPS = ("01", "02", "03", "reset")

ALLOWED_VERBS = {"SET", "USE", "CREATE", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "SELECT", "WITH", "DROP"}

# Things the scripts must never contain (checked on statement text with comments removed).
_FORBIDDEN = [
    ("ACCOUNTADMIN/SECURITYADMIN/ORGADMIN role", re.compile(r"(?i)\b(ACCOUNTADMIN|SECURITYADMIN|ORGADMIN)\b")),
    ("USE ROLE (scripts must run under the current role)", re.compile(r"(?i)\bUSE\s+(SECONDARY\s+)?ROLES?\b")),
    ("GRANT/REVOKE", re.compile(r"(?i)\b(GRANT|REVOKE)\b")),
    ("account-level object creation",
     re.compile(r"(?i)\bCREATE\s+(OR\s+REPLACE\s+)?(USER|ROLE|WAREHOUSE|INTEGRATION|NETWORK|RESOURCE|SHARE|ACCOUNT|API|SECRET)\b")),
    ("ALTER ACCOUNT/USER/ROLE", re.compile(r"(?i)\bALTER\s+(ACCOUNT|USER|ROLE|WAREHOUSE|SESSION\s+POLICY)\b")),
    ("Cortex dependency", re.compile(r"(?i)\bCORTEX\b")),
    ("dropping databases/schemas", re.compile(r"(?i)\bDROP\s+(DATABASE|SCHEMA)\b")),
]


@dataclass(frozen=True)
class ScriptStatement:
    index: int
    line: int
    text: str
    verb: str
    tags: frozenset = field(default_factory=frozenset)

    @property
    def summary(self) -> str:
        return " ".join(self.text.split())[:90]


def split_script(text: str) -> list:
    """Split SQL text into statements. Understands -- and /* */ comments, '...' strings,
    "..." identifiers and $$...$$ blocks. Comment lines of the form ``-- @tag`` that
    precede a statement attach that tag to it."""
    stmts, buf, pending = [], [], set()
    has_content = False
    line, start_line = 1, 1
    i, n = 0, len(text)

    def flush():
        nonlocal buf, pending, has_content
        body = "".join(buf).strip()
        if body:
            verb = body.split(None, 1)[0].upper()
            stmts.append(ScriptStatement(len(stmts) + 1, start_line, body, verb, frozenset(pending)))
        buf, pending, has_content = [], set(), False

    while i < n:
        ch = text[i]
        nxt = text[i + 1] if i + 1 < n else ""
        if ch == "-" and nxt == "-":
            end = text.find("\n", i)
            end = n if end == -1 else end
            comment = text[i + 2:end].strip()
            if not has_content and comment.startswith("@"):
                pending.add(comment[1:].split()[0])
            i = end
            continue
        if ch == "/" and nxt == "*":
            end = text.find("*/", i + 2)
            end = n if end == -1 else end + 2
            line += text.count("\n", i, end)
            i = end
            continue
        if ch == "'":
            j = i + 1
            while j < n:
                if text[j] == "'" and j + 1 < n and text[j + 1] == "'":
                    j += 2
                    continue
                if text[j] == "'":
                    break
                j += 1
            seg = text[i:j + 1]
        elif ch == '"':
            j = text.find('"', i + 1)
            j = n - 1 if j == -1 else j
            seg = text[i:j + 1]
        elif ch == "$" and nxt == "$":
            j = text.find("$$", i + 2)
            j = n - 1 if j == -1 else j + 1
            seg = text[i:j + 1]
        elif ch == ";":
            flush()
            i += 1
            continue
        else:
            if not has_content and not ch.isspace():
                start_line, has_content = line, True
            if ch == "\n":
                line += 1
            buf.append(ch)
            i += 1
            continue
        if not has_content:
            start_line, has_content = line, True
        buf.append(seg)
        line += seg.count("\n")
        i += len(seg)
    flush()
    return stmts


def check_script_safety(statements, allow_drop: bool = False) -> list:
    """Return a list of human-readable problems (empty list = script passes policy)."""
    problems = []
    for s in statements:
        loc = f"statement {s.index} (line {s.line}, {s.verb})"
        if s.verb not in ALLOWED_VERBS:
            problems.append(f"{loc}: verb {s.verb} is not allowed")
        if s.verb == "DROP":
            if not allow_drop:
                problems.append(f"{loc}: DROP is only allowed in the reset script")
            elif not re.match(r"(?i)^DROP\s+(TABLE|VIEW)\s+IF\s+EXISTS\s+[A-Z_]+\.[A-Z_]+$", " ".join(s.text.split())):
                problems.append(f"{loc}: only 'DROP TABLE|VIEW IF EXISTS SCHEMA.NAME' is allowed")
        for label, pat in _FORBIDDEN:
            if pat.search(s.text):
                problems.append(f"{loc}: contains forbidden construct: {label}")
    return problems


def load_script(step: str, sql_dir) -> list:
    if step not in SCRIPT_FILES:
        raise ValueError(f"Unknown step {step!r}; choose from {', '.join(SCRIPT_FILES)}")
    path = Path(sql_dir) / SCRIPT_FILES[step]
    return split_script(path.read_text(encoding="utf-8-sig"))   # tolerate a BOM added by Windows editors


# ------------------------------------------------------------------ execution
class ScriptExecutionError(Exception):
    def __init__(self, step, statement, category, message):
        super().__init__(message)
        self.step, self.statement, self.category, self.message = step, statement, category, message


@dataclass
class StepResult:
    step: str
    executed: int = 0
    skipped: int = 0
    seconds: float = 0.0
    result_sets: list = field(default_factory=list)  # (summary, columns, rows) for SELECTs


def _quote_sql_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def find_foreign_objects(service: SnowflakeService, database: str) -> list:
    """Objects that already exist under our names but do NOT carry the sample marker."""
    from copilot.utils.validators import quote_identifier
    db = quote_identifier(database)
    foreign = []
    try:
        res = service.run_metadata_query(
            f"SELECT TABLE_SCHEMA, TABLE_NAME, COMMENT FROM {db}.INFORMATION_SCHEMA.TABLES "
            f"WHERE TABLE_SCHEMA IN ('RAW','STAGING','ANALYTICS','GOVERNANCE')")
    except SnowflakeServiceError as exc:
        if exc.error_category == CAT_NOT_FOUND:
            return []   # database does not exist (yet): nothing can collide; step 01 will create it
        raise
    existing = {(r[0], r[1]): (r[2] or "") for r in res.rows}
    for key in SAMPLE_OBJECTS:
        if key in existing and SAMPLE_MARKER not in existing[key]:
            foreign.append(f"{key[0]}.{key[1]}")
    return foreign


def database_exists(conn, database: str) -> bool:
    cur = conn.cursor()
    try:
        cur.execute(f"SHOW DATABASES LIKE {_quote_sql_literal(database)}")
        return len(cur.fetchall()) > 0
    finally:
        cur.close()


def run_step(conn, step: str, statements, database: str, confirm_reset=None,
             progress=None, max_rows: int = 500) -> StepResult:
    """Execute one script on an open connection. Stops at the first error."""
    if not is_valid_identifier(database):
        raise ValueError("Database name must be an unquoted identifier (letters, digits, _, $).")
    result = StepResult(step)
    started = time.perf_counter()
    cur = conn.cursor()
    try:
        cur.execute(f"SET COPILOT_DB = {_quote_sql_literal(database.upper())}")
        for s in statements:
            if "default" in s.tags:
                result.skipped += 1
                continue
            if "confirm_gate" in s.tags:
                cur.execute(f"SET CONFIRM_RESET = {_quote_sql_literal(confirm_reset or 'NO')}")
                result.executed += 1
                continue
            if "skip_if_database_exists" in s.tags and database_exists(conn, database):
                result.skipped += 1
                if progress:
                    progress(step, s, "skipped (database already exists)")
                continue
            try:
                cur.execute(s.text)
                if s.verb in ("SELECT", "WITH"):
                    cols = tuple(d[0] for d in (cur.description or ()))
                    rows = [tuple(r) for r in cur.fetchmany(max_rows)]
                    result.result_sets.append((s.summary, cols, rows))
            except Exception as exc:
                err = classify_exception(exc)
                raise ScriptExecutionError(step, s, err.error_category, err.message) from None
            result.executed += 1
            if progress:
                progress(step, s, "ok")
    finally:
        cur.close()
        result.seconds = time.perf_counter() - started
    return result
