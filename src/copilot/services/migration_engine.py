"""Legacy SQL -> Snowflake migration helper (SQLGlot transpilation + manual-review warnings + manual Claude handoff).

A SQLGlot conversion is a DRAFT. Parsing and transpiling successfully is not proof of a successful migration: semantic differences
(NULL handling, date/time, numeric precision, string comparison, transactions, procedural code, identifiers) are detected by rules and
reported as manual-review warnings. Nothing is executed; DDL/DML text is never sent to Snowflake.
"""
from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field

import sqlglot
from sqlglot import exp
from sqlglot.errors import ErrorLevel, SqlglotError

from copilot.services.audit_service import STATUS_FAILURE, STATUS_SUCCESS, AuditService
from copilot.services.handoff_service import HandoffCenterService
from copilot.services.review_validator import find_execution_claims
from copilot.services.sql_logic_diff import compare_logic
from copilot.services.sql_validator import validate_sql

MODULE = "sql_migration"
DIALECTS = {"Oracle": "oracle", "SQL Server (T-SQL)": "tsql", "MySQL": "mysql", "PostgreSQL": "postgres"}
TARGET = "Snowflake SQL"
MANUAL, WARN, INFO = "manual review", "warning", "info"
DRAFT_NOTICE = ("DRAFT CONVERSION. SQLGlot returning a converted query does not prove a successful migration; every manual-review item must be "
                "checked by a person and the result tested against real data.")
_PROC = re.compile(r"(?is)\bcreate\s+(?:or\s+replace\s+)?(?:procedure|function|trigger|package(?:\s+body)?|event)\b|\bdeclare\b|\bcursor\b|\bwhile\b.*\bloop\b|"
                   r"\bexception\s+when\b|\bbegin\s+try\b|\braiserror\b|\bexecute\s+immediate\b|\bexec(?:ute)?\s+\w|\bloop\b\s*$|\bend\s+loop\b|\bif\b[^;]*\bthen\b")
_TXN = re.compile(r"(?is)\b(begin\s+tran(?:saction)?|commit|rollback|savepoint|set\s+(?:implicit_transactions|autocommit|transaction)|start\s+transaction|"
                  r"with\s*\(\s*(?:nolock|updlock|holdlock|rowlock)|for\s+update|lock\s+table|\bisolation\s+level)\b")
_TEMP = re.compile(r"(?is)(?:\bcreate\s+(?:global\s+)?temp(?:orary)?\s+table\b|#{1,2}[A-Za-z_]\w*|\b(?:declare|table)\s+@\w+\s+table\b|\binto\s+#)")
_LEGACY = {"oracle": (r"\bconnect\s+by\b", r"\bstart\s+with\b", r"\brownum\b", r"\(\+\)", r"\bprior\b", r"\bmodel\b\s+(?:dimension|partition)", r"\bdbms_\w+", r"\b\w+\.nextval\b|\b\w+\.currval\b", r"\bminus\b",
                      r"\bsysdate\b|\bsystimestamp\b"),
           "tsql": (r"@@\w+", r"\bopenquery\b|\bopenrowset\b", r"\b(?:cross|outer)\s+apply\b", r"\bwith\s*\(\s*nolock\s*\)", r"\bidentity\s*\(", r"\bmerge\b[\s\S]*\boutput\b", r"\bgo\b\s*$",
                    r"\bget(?:utc)?date\s*\(", r"\bconvert\s*\(\s*\w+\s*,[^)]*,\s*\d+\s*\)"),
           "mysql": (r"\bon\s+duplicate\s+key\b", r"\bgroup_concat\b", r"\bauto_increment\b", r"\bengine\s*=", r"`", r"\bstraight_join\b", r"\blimit\s+\d+\s*,\s*\d+", r"0000-00-00", r"\bdate_format\s*\("),
           "postgres": (r"\breturning\b", r"\bdistinct\s+on\b", r"\bon\s+conflict\b", r"\bgenerate_series\b", r"\$\$", r"\bserial\b|\bbigserial\b", r"\barray\s*\[", r"\binterval\s+'", r"\bat\s+time\s+zone\b", r"\bnow\s*\(")}
_LEFTOVER = (r"@@\w+", r"#{1,2}[A-Za-z_]\w*", r"`", r"\bTOP\s+\d+\b", r"\bROWNUM\b", r"\bCONNECT\s+BY\b", r"\(\+\)", r"\bAUTO_INCREMENT\b", r"\bSERIAL\b", r"\bNOLOCK\b", r"\bGETDATE\s*\(", r"\bSYSDATE\b",
             r"\bDBMS_\w+", r"\$\$", r"\bON\s+DUPLICATE\s+KEY\b", r"\bRETURNING\b", r"\bFROM\s+DUAL\b(?=\s+CONNECT)")


def strip_comments(sql: str) -> str:
    """Remove -- and /* */ comments from SQL TEXT (quote-aware). Used before regex scanning so commented-out code is not flagged."""
    out, i, n, q = [], 0, len(sql or ""), ""
    while i < n:
        c, two = sql[i], sql[i:i + 2]
        if q:
            out.append(c)
            if c == q:
                q = ""
            i += 1
        elif c in ("'", '"', "`"):
            q = c
            out.append(c)
            i += 1
        elif two == "--":
            while i < n and sql[i] != chr(10):
                i += 1
        elif two == "/*":
            j = sql.find("*/", i + 2)
            i = n if j < 0 else j + 2
            out.append(" ")
        else:
            out.append(c)
            i += 1
    return "".join(out)


@dataclass(frozen=True)
class Warn:
    category: str        # NULL_SEMANTICS DATE_TIME NUMERIC_PRECISION STRING_COMPARISON TRANSACTION STORED_PROCEDURE IDENTIFIER TEMP_TABLE UNSUPPORTED SYNTAX DDL_DML
    severity: str
    message: str


@dataclass
class Conversion:
    no: int
    source_sql: str
    converted_sql: str = ""
    kind: str = ""
    parse_ok: bool = True
    error: str = ""
    function_map: tuple = ()          # ((source expression, converted expression), ...)
    unsupported: tuple = ()
    messages: tuple = ()              # SQLGlot's own conversion warnings


@dataclass
class Migration:
    dialect_label: str
    dialect: str
    source_sql: str
    conversions: list = field(default_factory=list)
    warnings: list = field(default_factory=list)

    @property
    def converted_sql(self) -> str:
        return "\n\n".join(c.converted_sql.rstrip().rstrip(";") + ";" for c in self.conversions if c.converted_sql)

    @property
    def unsupported(self) -> list:
        return [u for c in self.conversions for u in c.unsupported]

    @property
    def manual(self) -> list:
        return [w for w in self.warnings if w.severity == MANUAL]

    @property
    def function_map(self) -> list:
        return [m for c in self.conversions for m in c.function_map]


class _Capture(logging.Handler):
    def __init__(self):
        super().__init__(logging.WARNING)
        self.messages: list = []

    def emit(self, record):
        self.messages.append(record.getMessage()[:300])


def _norm(s: str) -> str:
    return re.sub(r"\s+", "", s).upper()


def _kind(stmt) -> str:
    return type(stmt).__name__.upper()


def _semantic_warnings(dialect: str, text: str, stmts) -> list:
    out: list = []
    add = lambda c, s, m: out.append(Warn(c, s, m)) if (c, m) not in {(w.category, w.message) for w in out} else None
    nodes = [n for st in stmts for n in st.walk()] if stmts else []
    nodes = [n[0] if isinstance(n, tuple) else n for n in nodes]
    has = lambda t: any(isinstance(n, t) for n in nodes)
    low = text.lower()
    # ---- NULL semantics
    if dialect == "oracle":
        if any(isinstance(n, exp.Literal) and n.is_string and n.this == "" for n in nodes) or re.search(r"''", text):
            add("NULL_SEMANTICS", MANUAL, "Oracle treats the empty string '' as NULL; Snowflake keeps '' distinct from NULL. Comparisons, concatenation and NOT NULL columns behave differently.")
        if has(exp.DPipe):
            add("NULL_SEMANTICS", MANUAL, "Oracle's || treats NULL as an empty string; Snowflake's || returns NULL if either operand is NULL. Use COALESCE/CONCAT_WS if the Oracle behaviour is required.")
    if dialect == "tsql":
        if re.search(r"\bisnull\s*\(", low):
            add("NULL_SEMANTICS", MANUAL, "ISNULL returns the data type of its first argument (possible truncation); Snowflake IFNULL/COALESCE use the combined type.")
        if has(exp.Add) and re.search(r"'[^']*'\s*\+|\+\s*'[^']*'|\bvarchar\b|\bnvarchar\b", low):
            add("NULL_SEMANTICS", MANUAL, "T-SQL '+' string concatenation depends on CONCAT_NULL_YIELDS_NULL; Snowflake || returns NULL when an operand is NULL.")
    if dialect in ("tsql", "mysql") and has(exp.Order):
        add("NULL_SEMANTICS", MANUAL, "NULL ordering differs: SQL Server and MySQL sort NULLs first in ascending order; Snowflake sorts them last. Add NULLS FIRST/LAST to keep the order.")
    if dialect == "postgres" and has(exp.DPipe):
        add("NULL_SEMANTICS", INFO, "|| returns NULL if an operand is NULL in both PostgreSQL and Snowflake; CONCAT() differs (PostgreSQL CONCAT ignores NULL).")
    # ---- date / time
    if re.search(r"\b(sysdate|systimestamp|getdate|sysdatetime|now\s*\(|current_timestamp|curdate|current_date)\b", low):
        add("DATE_TIME", MANUAL, "Current date/time functions use different time zones and types (Snowflake CURRENT_TIMESTAMP is TIMESTAMP_LTZ in the session time zone). Check the TIMEZONE parameter and the column types.")
    if dialect == "oracle" and (re.search(r"\b(sysdate|date)\b\s*[-+]\s*\d", low) or has(exp.TsOrDsAdd) or re.search(r"\badd_months|months_between|trunc\s*\(", low)):
        add("DATE_TIME", MANUAL, "Oracle date arithmetic (date + n days), ADD_MONTHS, MONTHS_BETWEEN and TRUNC(date) need DATEADD/DATEDIFF/DATE_TRUNC rewrites; Oracle DATE also carries a time part, Snowflake DATE does not.")
    if dialect == "tsql" and re.search(r"\b(datediff|dateadd|datepart|datename|convert\s*\(\s*\w+\s*,[^)]*,\s*\d+)\b", low):
        add("DATE_TIME", MANUAL, "T-SQL DATEPART/DATENAME depend on DATEFIRST/language; CONVERT style codes have no direct equivalent; DATETIME has 3.33 ms precision versus TIMESTAMP_NTZ(9).")
    if dialect == "mysql" and re.search(r"\b(date_format|str_to_date|unix_timestamp|from_unixtime|timestampdiff)\b|0000-00-00", low):
        add("DATE_TIME", MANUAL, "MySQL format strings (%Y-%m-%d) and zero dates (0000-00-00) differ from Snowflake formats (YYYY-MM-DD); verify every format string.")
    if dialect == "postgres" and re.search(r"\b(interval|at\s+time\s+zone|date_trunc|timestamptz|timestamp\s+with)\b", low):
        add("DATE_TIME", MANUAL, "PostgreSQL INTERVAL arithmetic, AT TIME ZONE and timestamptz semantics differ from Snowflake TIMESTAMP_TZ/LTZ/NTZ; verify the resulting values.")
    # ---- numeric precision
    if dialect in ("tsql", "postgres") and has(exp.Div):
        add("NUMERIC_PRECISION", MANUAL, "Integer / integer returns an integer in this dialect but a decimal in Snowflake. Results change unless the operands are cast or FLOOR/DIV0 is used.")
    if dialect == "oracle" and any(isinstance(n, exp.DataType) and n.this in (exp.DataType.Type.DECIMAL, exp.DataType.Type.BIGDECIMAL) and not n.expressions for n in nodes):
        add("NUMERIC_PRECISION", MANUAL, "A NUMBER/DECIMAL with no precision keeps decimals in Oracle; Snowflake NUMBER defaults to NUMBER(38,0) and would drop the fraction. Declare precision and scale.")
    if re.search(r"\b(money|smallmoney|float|real|double)\b", low):
        add("NUMERIC_PRECISION", WARN, "MONEY/FLOAT/DOUBLE types map to NUMBER(19,4) or FLOAT with different rounding and precision; verify calculations and totals.")
    if re.search(r"\bround\s*\(|\btrunc(ate)?\s*\(|\bcast\s*\([^)]*\bas\s+(?:int|integer|decimal|numeric)", low):
        add("NUMERIC_PRECISION", WARN, "Rounding, truncation and casts between numeric types may differ at the edges (half-up vs banker's rounding, overflow behaviour). Test boundary values.")
    # ---- string comparison
    if dialect in ("mysql", "tsql") and re.search(r"(=|<>|!=|\blike\b|\bin\b)\s*'|'\s*(=|<>|!=)", low):
        add("STRING_COMPARISON", MANUAL, "Default collations in MySQL and SQL Server are case-insensitive; Snowflake comparisons and LIKE are case-sensitive. Use ILIKE, UPPER() or COLLATE 'en-ci' where the old behaviour is relied on.")
    if dialect in ("oracle", "postgres") and re.search(r"\bchar\s*\(|\bbpchar\b|\bcollate\b", low):
        add("STRING_COMPARISON", WARN, "Fixed-length CHAR comparison and explicit collations differ (blank padding); verify equality semantics.")
    if re.search(r"\b(trim|rtrim|ltrim)\b|\blen\s*\(|\blength\s*\(", low):
        add("STRING_COMPARISON", INFO, "Trailing-space handling in LEN/LENGTH/TRIM differs between systems (T-SQL LEN ignores trailing spaces).")
    # ---- transactions, procedures, temp tables
    if _TXN.search(text):
        add("TRANSACTION", MANUAL, "Transaction control or locking hints found. Snowflake uses READ COMMITTED, auto-commits DDL, has no SAVEPOINT or lock hints; transaction boundaries must be redesigned.")
    if _PROC.search(text) or has(exp.Command) and re.search(r"(?i)\bcreate\b|\bbegin\b|\bdeclare\b|\bexec", text):
        add("STORED_PROCEDURE", MANUAL, "Procedural code (procedures, functions, triggers, cursors, loops, exception handling, dynamic SQL) is not semantically transpiled. Rewrite it as Snowflake Scripting or a JavaScript/Python procedure and test it. Triggers do not exist in Snowflake.")
    if _TEMP.search(text):
        add("TEMP_TABLE", MANUAL, "Temporary tables / table variables are used. Snowflake TEMPORARY tables are session-scoped, have no #name convention, and table variables must be rewritten.")
    # ---- identifiers
    q = [n for n in nodes if isinstance(n, exp.Identifier) and n.args.get("quoted")]
    if any(n.this != n.this.upper() for n in q) or (dialect == "postgres" and re.search(r"(?m)\b[a-z]+_[a-z_]+\b", text) is not None and not q and False):
        add("IDENTIFIER", MANUAL, "Quoted mixed-case or lower-case identifiers become case-sensitive in Snowflake. Unquoted identifiers are folded to UPPER CASE (PostgreSQL folds to lower), so object names may no longer match.")
    elif dialect == "postgres":
        add("IDENTIFIER", INFO, "PostgreSQL folds unquoted identifiers to lower case; Snowflake folds them to upper case. Name comparisons against metadata views must use upper case.")
    if dialect in ("mysql", "tsql") and re.search(r"`|\[\w[\w ]*\]", text):
        add("IDENTIFIER", INFO, "Backtick or [bracket] identifier quoting is converted to double quotes, which makes those identifiers case-sensitive in Snowflake.")
    # ---- DDL/DML
    kinds = {_kind(s) for s in stmts}
    dml = kinds & {"INSERT", "UPDATE", "DELETE", "MERGE", "CREATE", "DROP", "ALTER", "TRUNCATETABLE"}
    if dml:
        add("DDL_DML", INFO, f"The SQL contains {', '.join(sorted(dml))}. Only converted TEXT is produced; this application never executes DDL or DML.")
    for pat in _LEGACY.get(dialect, ()):
        m = re.search(pat, low if pat.islower() else text, re.I | re.M)
        if m:
            add("UNSUPPORTED", MANUAL, f"Legacy construct '{m.group(0).strip()[:40]}' ({dialect}) usually has no direct Snowflake equivalent or needs a rewrite; verify the converted text.")
    return out


def convert(sql: str, dialect_label: str) -> Migration:
    """Transpile ``sql`` from the chosen legacy dialect to Snowflake and collect warnings. Never executes anything."""
    if dialect_label not in DIALECTS:
        raise ValueError(f"Unsupported source dialect {dialect_label!r}. Choose one of: {', '.join(DIALECTS)}.")
    d = DIALECTS[dialect_label]
    m = Migration(dialect_label, d, sql)
    clean = strip_comments(sql or "")
    if not clean.strip():
        m.warnings.append(Warn("SYNTAX", MANUAL, "No SQL was supplied."))
        return m
    cap = _Capture()
    lg = logging.getLogger("sqlglot")
    lg.addHandler(cap)
    try:
        try:
            stmts = [s for s in sqlglot.parse(clean, read=d) if s is not None and not isinstance(s, exp.Semicolon)]
        except SqlglotError as exc:
            m.conversions.append(Conversion(1, sql.strip(), "", "UNPARSED", False, (str(exc).splitlines() or ["parse error"])[0][:300]))
            m.warnings.append(Warn("SYNTAX", MANUAL, f"The SQL could not be parsed as {dialect_label}: {m.conversions[0].error}. Convert it manually or with Claude (manual handoff)."))
            m.warnings += _semantic_warnings(d, clean, [])
            return m
        for i, st in enumerate(stmts, 1):
            cap.messages.clear()
            try:
                out = st.sql(dialect="snowflake", pretty=True, unsupported_level=ErrorLevel.WARN)
            except SqlglotError as exc:
                m.conversions.append(Conversion(i, st.sql(dialect=d), "", _kind(st), False, str(exc)[:300]))
                continue
            fmap, seen = [], set()
            for f in st.find_all(exp.Func):
                if isinstance(f, (exp.Column, exp.Literal, exp.Paren, exp.Alias)) or isinstance(f, exp.Anonymous):
                    continue
                a, b = " ".join(f.sql(dialect=d).split())[:90], " ".join(f.sql(dialect="snowflake").split())[:90]
                if _norm(a) != _norm(b) and (a, b) not in seen:
                    seen.add((a, b))
                    fmap.append((a, b))
            unsup = tuple(dict.fromkeys(f"{n.name}() is not known to SQLGlot for {dialect_label}; it was passed through unchanged and may not exist in Snowflake"
                                        for n in st.find_all(exp.Anonymous) if n.name))
            m.conversions.append(Conversion(i, st.sql(dialect=d, pretty=True), out, _kind(st), True, "", tuple(fmap[:40]), unsup, tuple(dict.fromkeys(cap.messages))))
        m.warnings += _semantic_warnings(d, clean, stmts)
        for c in m.conversions:
            m.warnings += [Warn("UNSUPPORTED", MANUAL, x) for x in c.unsupported]
            m.warnings += [Warn("UNSUPPORTED", MANUAL, f"SQLGlot reported: {x}") for x in c.messages]
    finally:
        lg.removeHandler(cap)
    return m


# ------------------------------------------------------------------------------------------ validation
@dataclass
class Validation:
    statements: list = field(default_factory=list)      # (no, parse_ok, kind, executable, note)
    leftovers: list = field(default_factory=list)
    syntax_ok: bool = False
    note: str = ("Parsing as Snowflake SQL with SQLGlot checks syntax only. It does not prove the statement is valid in Snowflake, "
                 "that the objects exist, or that results equal the original.")


def validate_converted(sql: str) -> Validation:
    v = Validation()
    if not (sql or "").strip():
        return v
    try:
        stmts = [s for s in sqlglot.parse(strip_comments(sql), read="snowflake") if s is not None and not isinstance(s, exp.Semicolon)]
    except SqlglotError as exc:
        v.statements.append((1, False, "", False, (str(exc).splitlines() or ["parse error"])[0][:200]))
        v.leftovers = [mm.group(0).strip()[:40] for pat in _LEFTOVER for mm in [re.search(pat, strip_comments(sql), re.I)] if mm]
        return v
    for i, s in enumerate(stmts, 1):
        r = validate_sql(s.sql(dialect="snowflake"))
        v.statements.append((i, True, _kind(s), r.is_executable, "read-only SELECT" if r.is_executable else "not executable by this application (DDL/DML/other: review and run manually)"))
    for pat in _LEFTOVER:
        mm = re.search(pat, strip_comments(sql), re.I)
        if mm:
            v.leftovers.append(mm.group(0).strip()[:40])
    v.syntax_ok = bool(stmts) and all(s[1] for s in v.statements)
    return v


def compare_versions(automatic: str, manual: str) -> dict:
    """Structural comparison of the SQLGlot draft with a manually supplied (Claude) conversion. Heuristic, not proof."""
    out = {"comparable": False, "summary": "", "changes": []}
    if not (automatic or "").strip() or not (manual or "").strip():
        return out
    try:
        d = compare_logic(automatic, manual)
    except Exception as exc:    # noqa: BLE001 - the comparison is advisory
        out["summary"] = f"Could not compare: {str(exc)[:120]}"
        return out
    out.update(comparable=d.comparable, summary=d.summary if d.comparable else d.error, changes=[c.text for c in d.changes] if d.comparable else [])
    return out


_CLAIMS = re.compile(r"(?i)\b(successfully (?:migrated|converted)|fully (?:equivalent|compatible)|100% (?:equivalent|compatible)|identical (?:results|behaviou?r)|no (?:manual )?(?:changes|review) (?:are |is )?(?:needed|required))\b")


def extract_sql(text: str, heading: str = r"converted\s+snowflake") -> str:
    """The converted SQL block of a pasted reply: first ```sql block after a 'Converted Snowflake SQL' heading, else the only/first block."""
    m = re.search(rf"(?im)^#{{1,6}}.*{heading}.*$", text or "")
    pos = m.end() if m else 0
    b = re.search(r"```(?:sql|snowflake)?[ \t]*\r?\n(.*?)```", (text or "")[pos:], re.S | re.I) or re.search(r"```(?:sql|snowflake)?[ \t]*\r?\n(.*?)```", text or "", re.S | re.I)
    return b.group(1).strip() if b else ""


def reply_issues(text: str) -> list:
    out = []
    if _CLAIMS.search(text or ""):
        out.append("The reply asserts the migration is complete or equivalent. Treat that as unverified until the result is tested against data.")
    if find_execution_claims(text or ""):
        out.append("The reply claims SQL was run or validated; Claude cannot run SQL and no results were supplied.")
    return out


def build_report(m: Migration, manual_sql: str = "", validation: Validation | None = None, comparison: dict | None = None, assumptions=(), generated_at: str = "",
                 reply_origin: str = "") -> str:
    L = ["# SQL Migration Report", "", f"- Generated: {generated_at} UTC", f"- Source dialect: {m.dialect_label}", f"- Target dialect: {TARGET}", "",
         f"> **{DRAFT_NOTICE}**", "", "## 1. Original SQL", "", "```sql", m.source_sql.strip(), "```", "",
         "## 2. Converted SQL (SQLGlot draft, deterministic)", "", "```sql", m.converted_sql or "-- nothing could be converted automatically", "```", ""]
    if manual_sql.strip():
        L += [f"## 3. Converted SQL supplied manually ({reply_origin or 'MANUALLY PROVIDED CLAUDE RESPONSE'}; not verified)", "", "```sql", manual_sql.strip(), "```", ""]
        if comparison and comparison.get("comparable"):
            L += ["Structural comparison of the draft and the manual version (heuristic): " + comparison["summary"], ""] + [f"- {c}" for c in comparison["changes"]] + [""]
    L += ["## 4. Converted expressions", ""]
    L += ["| Source expression | Snowflake expression |", "|---|---|"] + [f"| `{a.replace('|', '/')}` | `{b.replace('|', '/')}` |" for a, b in m.function_map] if m.function_map else ["No function or expression text changed."]
    L += ["", "## 5. Unsupported or unknown expressions", ""] + ([f"- {u}" for u in m.unsupported] or ["None detected by SQLGlot. Rule-based items are in sections 6 and 7."])
    L += ["", "## 6. Manual changes required (manual review)", ""] + ([f"- [{w.category}] {w.message}" for w in m.manual] or ["None flagged. This does not mean none are needed."])
    L += ["", "## 7. Semantic differences and other warnings", ""] + ([f"- [{w.severity.upper()}] {w.category}: {w.message}" for w in m.warnings if w.severity != MANUAL] or ["None flagged."])
    L += ["", "## 8. Validation results", ""]
    if validation is None or not validation.statements:
        L += ["No converted SQL was validated."]
    else:
        L += ["| Statement | Parses as Snowflake SQL (SQLGlot) | Type | Executable here | Note |", "|---|---|---|---|---|"] + \
             [f"| {n} | {'yes' if ok else 'NO'} | {k} | {'yes' if ex else 'no'} | {note.replace('|', '/')} |" for n, ok, k, ex, note in validation.statements]
        L += ["", validation.note] + ([f"Legacy constructs still present in the converted text: {', '.join(validation.leftovers)}"] if validation.leftovers else [])
    L += ["", "## 9. Assumptions", ""] + [f"- {a}" for a in ("The supplied SQL is complete and is the code that runs today.", "The source dialect selected by the user is the real one.",
                                                            "Source and target data types are not known unless metadata was supplied; type mappings are generic.", *assumptions)]
    L += ["", "---", "Generated by the Snowflake AI Engineering Copilot. No AI was called. Review before sharing."]
    return "\n".join(L) + "\n"


class MigrationService:
    def __init__(self, handoff: HandoffCenterService, audit: AuditService):
        self._hc, self._audit = handoff, audit

    def convert(self, sql: str, dialect_label: str) -> Migration:
        start = time.perf_counter()
        m = convert(sql, dialect_label)
        bad = any(not c.parse_ok for c in m.conversions) or not m.conversions
        self._audit.record(MODULE, "migration_convert", STATUS_FAILURE if bad else STATUS_SUCCESS, (time.perf_counter() - start) * 1000, "input" if bad else "none")
        return m

    def create_prompt(self, m: Migration, requirement: str = ""):
        start = time.perf_counter()
        ctx = (requirement.strip() or "Convert the legacy SQL to Snowflake SQL, preserving business logic.") + (
            "\n\nDraft produced by this application with SQLGlot (UNVERIFIED, may be wrong):\n```sql\n" + (m.converted_sql or "-- none") + "\n```\n"
            "Warnings detected by fixed rules (review each): " + "; ".join(f"[{w.category}] {w.message[:110]}" for w in m.warnings[:12]) +
            "\nDo not silently change NULL semantics, date/time behaviour, numeric precision, string comparison, transaction semantics or stored procedure behaviour; "
            "list every such difference and mark conversions that need manual technical review.")
        try:
            p = self._hc.create_prompt("SQL_MIGRATION", {"requirement": ctx, "source_dialect": m.dialect_label, "source_sql": m.source_sql})
        except Exception as exc:
            self._audit.record(MODULE, "migration_prompt", "REJECTED", (time.perf_counter() - start) * 1000, getattr(exc, "error_category", "input"))
            raise
        self._audit.record(MODULE, "migration_prompt", STATUS_SUCCESS, (time.perf_counter() - start) * 1000)
        return p

    def check_reply(self, prompt, text: str, origin: bool = False) -> dict:
        start = time.perf_counter()
        base = self._hc.submit_and_validate(prompt, text, origin)
        sql = extract_sql(text)
        v = validate_converted(sql) if sql else Validation()
        self._audit.record(MODULE, "migration_reply", STATUS_SUCCESS if base.status != "INVALID" else STATUS_FAILURE, (time.perf_counter() - start) * 1000,
                           "none" if base.status != "INVALID" else "response_format")
        return {"base": base, "sql": sql, "validation": v, "issues": reply_issues(text)}
