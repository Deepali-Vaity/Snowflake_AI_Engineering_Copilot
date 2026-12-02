"""Data-engineering test case generator: deterministic cases from metadata, SQL and DQ rules + a parser for manually supplied Claude cases.

Every case starts NOT_RUN with an EMPTY actual result; only a person changes status. Nothing is executed here. Validation SQL is generated
only where it can be derived and must be a read-only SELECT (checked with the AST guard). Missing business rules are listed, not guessed.
"""
from __future__ import annotations

import csv
import io
import re
import time
from dataclasses import dataclass, field, replace

from sqlglot import exp

from copilot.services.audit_service import STATUS_SUCCESS, AuditService
from copilot.services.dq_engine import ACCEPTED_VALUES, DATE_VALIDITY, MIN_MAX, NOT_NULL, REF_INTEGRITY, UNIQUE, DqRule, build_sql
from copilot.services.etl_checks import ident, qualified
from copilot.services.etl_lineage import analyze_script
from copilot.services.etl_mapping import PASS_THROUGH, build_mapping
from copilot.services.handoff_service import HandoffCenterService
from copilot.services.prompt_builder import MetadataContext, table_meta_from_structure
from copilot.services.review_validator import find_execution_claims
from copilot.services.safe_sql import is_read_only

MODULE = "test_generator"
CATEGORIES = ("Positive", "Negative", "Boundary", "NULL", "Duplicate", "Referential integrity", "Transformation", "Regression", "Performance", "Failure handling")
STATUSES = ("NOT_RUN", "PASS", "FAIL", "BLOCKED")
PRIORITIES = ("High", "Medium", "Low")
GEN, CLAUDE = "RULE-GENERATED (deterministic)", "MANUALLY PROVIDED CLAUDE RESPONSE"
FIELDS = ("test_id", "scenario", "preconditions", "test_data", "steps", "expected_result", "actual_result", "status", "priority", "category",
          "validation_sql", "source", "notes")
HEAD = ("Test case ID", "Test scenario", "Preconditions", "Test data", "Execution steps", "Expected result", "Actual result", "Status", "Priority",
        "Test category", "Validation SQL", "Source", "Notes")


@dataclass
class TestCase:
    __test__ = False                      # not a pytest class
    test_id: str
    scenario: str
    preconditions: str = ""
    test_data: str = ""
    steps: str = ""
    expected_result: str = ""
    actual_result: str = ""
    status: str = "NOT_RUN"
    priority: str = "Medium"
    category: str = "Positive"
    validation_sql: str = ""
    source: str = GEN
    notes: str = ""


@dataclass
class GenResult:
    cases: list = field(default_factory=list)
    missing_rules: list = field(default_factory=list)
    notes: list = field(default_factory=list)


def _find(structures, name: str):
    want = [p.upper() for p in name.split(".") if p]
    hits = [s for s in structures if [s.database.upper(), s.schema.upper(), s.name.upper()][-len(want):] == want]
    return hits[0] if len(hits) == 1 else None


def _ok(sql: str) -> str:
    return sql if sql and is_read_only(sql) else ""


def _criteria(text: str) -> list:
    out = []
    for ln in (text or "").splitlines():
        s = re.sub(r"^\s*(?:[-*+]|\d+[.)]|AC\d*[:.)]?)\s*", "", ln).strip()
        if len(s) > 3:
            out.append(s)
    return out


def generate(story: str = "", criteria: str = "", requirement: str = "", structures=(), target: str = "", sql: str = "", rules=()) -> GenResult:
    """Deterministic test cases. All inputs optional; the more is supplied, the more is derived."""
    g, cases = GenResult(), []
    tgt = _find(structures, target) if target else None
    script = analyze_script(sql, structures) if sql.strip() else None
    model = script.pick(target) if script and script.statements else None
    mp = build_mapping(model, structures, tgt, target) if model else None
    if model and not tgt and model.target:
        tgt = _find(structures, model.target)
    tname = qualified(tgt.qualified) if tgt else (qualified(target) if target else "<TARGET_TABLE>")

    def add(cat, scen, pre="", data="", steps="", exp_="", sql_="", prio="Medium", note=""):
        cases.append(TestCase("", scen, pre, data, steps, exp_, priority=prio, category=cat, validation_sql=_ok(sql_), notes=note))

    ac = _criteria(criteria)
    for i, c in enumerate(ac, 1):
        measurable = bool(re.search(r"\d|'[^']+'|\bnull\b|\bequal|\bmust\b|\bshould\b|\bpopulated\b|\bnot\b|\bdefault\b|\bunique\b", c, re.I))
        add("Positive", f"AC-{i}: {c[:140]}", "Source and target tables available in the test environment", "To be defined: derive from the criterion", "1. Prepare data meeting the criterion. 2. Run the load. 3. Compare the target with the criterion.",
            c, prio="High", note="" if measurable else "Criterion has no measurable expected value; refine it.")
        if not measurable:
            g.missing_rules.append(f"Acceptance criterion {i} is not measurable: '{c[:80]}'")
    if not ac:
        g.missing_rules.append("No acceptance criteria were supplied; positive tests cannot be tied to agreed expectations.")
    if mp and mp.rows:
        srcs = list(dict.fromkeys(model.source_tables))
        counts = f"SELECT (SELECT COUNT(*) FROM {tname}) AS target_rows" + "".join(f", (SELECT COUNT(*) FROM {qualified(s)}) AS source_rows_{i}" for i, s in enumerate(srcs, 1))
        filt = bool(model.filters or model.joins or model.group_by or model.distinct)
        add("Positive", "Target row count reflects the source after the documented filters and joins", "Load has completed", "Full source data", "1. Run the load. 2. Count rows on both sides.",
            "Counts are equal only if no filter, join or aggregation removes rows." + (" This SQL has them: explain every difference." if filt else ""), counts, "High")
        direct = [r for r in mp.rows if r.kind in PASS_THROUGH and len(r.source_columns) == 1]
        if direct:
            add("Positive", f"{len(direct)} pass-through column(s) are loaded unchanged", "Load has completed", ", ".join(r.target_column for r in direct[:8]), "1. Join source and target on the key. 2. Compare values NULL-safely.",
                "No differences for pass-through columns.", "", "High", "Needs a key join; see the generated validation queries of the ETL documentation.")
        for r in mp.rows:
            if r.kind in ("CASE",) or "CASE" in r.functions:
                m = analyze_script(sql, structures)
                branches = []
                for stmt_model in m.statements[:1]:
                    pass
                for br in re.finditer(r"WHEN\s+('[^']*'|\d+(?:\.\d+)?)\s+THEN\s+('[^']*'|\d+(?:\.\d+)?|NULL)", r.transformation, re.I):
                    branches.append((br.group(1), br.group(2)))
                for cond, res in branches[:6]:
                    add("Transformation", f"{r.target_column}: source value {cond} gives {res}", "Source row with the value exists", f"{r.source_columns[0].rsplit('.', 1)[-1] if r.source_columns else 'source column'} = {cond}",
                        "1. Load one row with the value. 2. Read the target column.", f"{r.target_column} = {res}", "", "High", "Derived from the CASE expression in the SQL.")
                if not re.search(r"\bELSE\b", r.transformation, re.I):
                    add("NULL", f"{r.target_column}: value matching no CASE branch", "Source row whose value is not listed", "Value outside the listed ones, and NULL", "1. Load the row. 2. Read the target column.",
                        f"{r.target_column} is NULL (no ELSE branch) unless the business rule says otherwise",
                        f"SELECT COUNT(*) AS null_rows FROM {tname} WHERE {ident(r.target_column)} IS NULL", "High", "CASE without ELSE")
                    g.missing_rules.append(f"{r.target_column}: expected result for values matching no CASE branch is not specified.")
            elif r.kind not in PASS_THROUGH:
                add("Transformation", f"{r.target_column}: expression {r.transformation[:100]}", "Source rows covering typical and edge values", ", ".join(s.rsplit('.', 1)[-1] for s in r.source_columns) or "constants",
                    "1. Compute the expected value independently. 2. Compare with the target.", "Target equals the independently computed value", "", "High")
                if r.target_nullable is False:
                    g.missing_rules.append(f"{r.target_column}: NOT NULL target fed by an expression; behaviour when inputs are NULL is not specified.")
        for r in mp.uncertain:
            g.missing_rules.append(f"{r.target_column}: mapping is UNCERTAIN ({'; '.join(r.reasons)[:100]}); confirm before testing.")
        for r in mp.rows:
            if r.kind not in PASS_THROUGH and r.source_columns:
                for s in r.source_columns[:1]:
                    st = _find(structures, s.rsplit(".", 1)[0])
                    c = st.column(s.rsplit(".", 1)[1]) if st else None
                    if c is not None and c.nullable:
                        add("NULL", f"NULL input for {s.rsplit('.', 1)[-1]} feeding {r.target_column}", "Source row with NULL in the column", f"{s.rsplit('.', 1)[-1]} = NULL", "1. Load the row. 2. Read the target.",
                            "Behaviour follows the expression; the business rule is not supplied", f"SELECT COUNT(*) AS null_rows FROM {tname} WHERE {ident(r.target_column)} IS NULL", "Medium",
                            "Expected value must be agreed with the business.")
        for j in model.joins:
            if j.kind in ("INNER", "LEFT"):
                add("Referential integrity", f"Source row without a match in {j.table.split('.')[-1]} ({j.kind} JOIN)", "Child row whose key is absent from the joined table", f"Key not present in {j.table.split('.')[-1]}",
                    "1. Load the row. 2. Check whether it reaches the target.", "INNER JOIN: row is excluded. LEFT JOIN: row is loaded with NULLs for the joined columns." , "", "High")
            st = _find(structures, j.table)
            if st is not None and j.right_columns and not ({p.upper() for p in st.primary_key} <= set(j.right_columns) and st.primary_key):
                k = ", ".join(ident(c) for c in j.right_columns)
                add("Duplicate", f"Join fan-out: duplicate keys in {st.name}", "Joined table holds two rows for one key", f"two rows with the same {', '.join(j.right_columns)}", "1. Insert the duplicate key. 2. Run the load.",
                    "Source row appears once in the target, or the duplication is a documented rule", f"SELECT {k}, COUNT(*) AS rows_per_key FROM {qualified(st.qualified)} GROUP BY {k} HAVING COUNT(*) > 1 LIMIT 100", "High")
        if model.kind == "INSERT":
            add("Regression", "Re-running the load does not double the target", "Load already ran once", "Same source data", "1. Run the load twice. 2. Compare row counts.",
                "Target row count is unchanged after the second run" + ("" if any(k in ("TRUNCATE", "DELETE") for k, _ in script.other) else " (no TRUNCATE/DELETE is in the SQL: a plain INSERT will double it)"),
                f"SELECT COUNT(*) AS target_rows FROM {tname}", "High")
    if tgt is not None:
        pk = [c.upper() for c in tgt.primary_key]
        if pk:
            k = ", ".join(ident(c) for c in pk)
            add("Duplicate", f"Duplicate primary key {', '.join(pk)} in the target", "Source contains two rows with the same key", f"two rows with the same {', '.join(pk)}", "1. Load duplicate keys. 2. Check the target.",
                "No duplicate keys in the target (Snowflake does not enforce the key; the load logic must)", f"SELECT {k}, COUNT(*) AS duplicate_count FROM {tname} GROUP BY {k} HAVING COUNT(*) > 1 LIMIT 100", "High")
        for c in tgt.columns:
            if not c.nullable and not c.is_identity:
                add("Negative", f"NULL in NOT NULL column {c.name}", "Source row with NULL for the column", f"{c.name} = NULL", "1. Load the row.", "The load fails or the row is rejected; no NULL reaches the target",
                    f"SELECT COUNT(*) AS null_rows FROM {tname} WHERE {ident(c.name)} IS NULL", "High")
            if c.data_type.upper() in ("TEXT", "VARCHAR") and c.char_max_length:
                n = c.char_max_length
                add("Boundary", f"{c.name}: length {n} and {n + 1}", "Source rows with exactly the maximum length and one more", f"'{'x' * min(n, 8)}...' (len {n}) and (len {n + 1})",
                    "1. Load both rows.", f"Length {n} loads; length {n + 1} fails or is truncated per policy",
                    f"SELECT COUNT(*) AS too_long FROM {tname} WHERE LENGTH({ident(c.name)}) > {n}", "Medium")
            if c.data_type.upper() in ("NUMBER", "FIXED") and c.numeric_precision:
                mx = 10 ** (c.numeric_precision - (c.numeric_scale or 0)) - 1
                add("Boundary", f"{c.name}: maximum {mx} and overflow {mx + 1}", "Source rows at and beyond the type limit", f"{mx} and {mx + 1}", "1. Load both rows.",
                    f"{mx} loads; {mx + 1} fails with a numeric overflow", f"SELECT COUNT(*) AS over_limit FROM {tname} WHERE ABS({ident(c.name)}) > {mx}", "Medium")
        if tgt.row_count:
            add("Performance", f"Volume: about {tgt.row_count:,} rows in the target (Snowflake metadata)", "Production-like data volume", f"~{tgt.row_count:,} rows",
                "1. Run the load on a representative volume. 2. Record query history (SQL Optimizer module). 3. Compare with the agreed SLA.", "Load finishes within the SLA (no SLA supplied: not testable yet)", "", "Low",
                "Measured evidence must come from Snowflake query history; none is claimed here.")
            g.missing_rules.append("No performance SLA (maximum duration or cost) was supplied.")
    for r in rules:
        sq = build_sql(r, structures).count_sql if r.rule_type and r.table else ""
        cat = {NOT_NULL: "Negative", UNIQUE: "Duplicate", ACCEPTED_VALUES: "Negative", REF_INTEGRITY: "Referential integrity", MIN_MAX: "Boundary", DATE_VALIDITY: "Boundary"}.get(r.rule_type, "Regression")
        data = ""
        if r.rule_type == MIN_MAX:
            lo, hi = r.params.get("min"), r.params.get("max")
            data = f"min {lo}, min-1, max {hi}, max+1"
        elif r.rule_type == ACCEPTED_VALUES:
            data = f"each accepted value ({', '.join(map(str, r.params.get('values', [])[:5]))}) and one value outside the list"
        add(cat, f"DQ rule {r.rule_id} ({r.rule_type}) on {r.table}.{r.column}", "Data loaded", data, "1. Load data. 2. Run the DQ rule.", "Rule result is PASS (failed rows within the allowed percentage)", sq, "High")
    add("Regression", "Columns not touched by the change keep their values", "Baseline snapshot taken before the change", "Same source data before and after", "1. Snapshot. 2. Apply the change. 3. Compare unchanged columns.",
        "No differences in unchanged columns", "", "Medium")
    for scen, data, expct in (("Source table missing", "Rename or hide a source table in a test schema", "The load fails with an object-not-found error; nothing is partially loaded silently"),
                              ("Insufficient privileges on the target", "Run with a role lacking INSERT", "The load fails with an access-control error; no data changes"),
                              ("Value that cannot be converted", "A non-numeric string in a numeric source column", "Behaviour is documented: error (CAST) or NULL/reject (TRY_CAST)"),
                              ("Failure half-way through the load", "Force an error in a late statement", "Target is left in a defined state (rolled back or restartable); no half-loaded data is reported as complete")):
        add("Failure handling", scen, "Test environment only", data, "1. Create the condition. 2. Run the load. 3. Inspect the target and the error.", expct, "", "Medium")
    if not rules:
        g.missing_rules.append("No data quality rules were supplied; rule-based tests were not generated.")
    if not requirement.strip() and not story.strip():
        g.missing_rules.append("No user story or requirement was supplied; business intent is unknown.")
    order = {c: i for i, c in enumerate(CATEGORIES)}
    cases.sort(key=lambda c: order.get(c.category, 99))
    g.cases = [replace(c, test_id=f"TC-{i:03d}") for i, c in enumerate(cases, 1)]
    g.missing_rules = list(dict.fromkeys(g.missing_rules))
    return g


# ------------------------------------------------------------------------------------------- Claude response
_SYN = {"test_id": ("test case id", "test id", "tc id", "id"), "scenario": ("test scenario", "scenario", "title", "name", "description"),
        "preconditions": ("preconditions", "precondition", "pre-conditions"), "test_data": ("test data", "data", "input"), "steps": ("execution steps", "steps", "step"),
        "expected_result": ("expected result", "expected", "expected outcome"), "validation_sql": ("validation sql", "sql", "query", "validation query"),
        "priority": ("priority", "prio"), "category": ("test category", "category", "type")}
_IGNORED = ("actual result", "actual", "status", "result", "pass/fail")
_CAT_KW = (("Referential integrity", r"referential|orphan|foreign|parent"), ("Duplicate", r"duplicate|unique|fan-?out"), ("NULL", r"\bnull\b"), ("Boundary", r"boundary|limit|maximum|minimum|overflow|edge"),
           ("Negative", r"negative|invalid|reject|fail"), ("Transformation", r"transform|derive|calculat|mapping|case when"), ("Regression", r"regression|re-?run|idempot"),
           ("Performance", r"performance|volume|latency|sla"), ("Failure handling", r"failure|error handling|rollback|recover"), ("Positive", r"positive|happy|valid"))


@dataclass
class ParseResult:
    cases: list = field(default_factory=list)
    issues: list = field(default_factory=list)


def _cells(line: str) -> list:
    return [c.strip() for c in line.strip().strip("|").split("|")]


def _norm_prio(p: str) -> str:
    s = (p or "").strip().lower()
    return "High" if s.startswith(("h", "p1", "crit", "1")) else "Low" if s.startswith(("l", "p3", "3")) else "Medium" if s else ""


def _infer_cat(*texts) -> str:
    t = " ".join(texts).lower()
    return next((c for c, kw in _CAT_KW if re.search(kw, t)), "")


def parse_response(text: str) -> ParseResult:
    """Structured test records from a pasted reply (Markdown table with a header row, or '### TC-001' blocks). Never accepts results."""
    res, lines = ParseResult(), (text or "").splitlines()
    fence, hdr, block_sql, last_id, in_fence, buf = False, None, {}, "", False, []
    rows = []
    for ln in lines:
        s = ln.strip()
        if s.startswith("```"):
            if in_fence:
                if last_id and re.match(r"(?i)\s*(select|with)\b", "\n".join(buf)):
                    block_sql[last_id] = "\n".join(buf).strip().rstrip(";")
                buf = []
            in_fence = not in_fence
            continue
        if in_fence:
            buf.append(ln)
            continue
        m = re.search(r"\b((?:TC|TEST)[-_ ]?\d+)\b", s, re.I)
        if m and not s.startswith("|"):
            last_id = m.group(1).upper().replace(" ", "-").replace("_", "-")
        if s.startswith("|") and s.count("|") >= 3:
            cs = _cells(s)
            if all(re.fullmatch(r":?-{2,}:?", c) for c in cs if c):
                continue
            low = [c.lower().strip("* ") for c in cs]
            if hdr is None and any(l in sum((list(v) for v in _SYN.values()), []) for l in low) and sum(l in sum((list(v) for v in _SYN.values()), []) for l in low) >= 3:
                hdr = {}
                for i, l in enumerate(low):
                    key = next((k for k, v in _SYN.items() if l in v), None)
                    if key and key not in hdr.values():
                        hdr[i] = key
                    elif l in _IGNORED:
                        hdr[i] = "_ignored"
                continue
            if hdr is not None and len(cs) >= 2:
                rows.append(cs)
        elif hdr is not None and rows and not s:
            hdr = hdr          # keep the table open across blank lines
    if hdr and rows:
        if "_ignored" in hdr.values():
            res.issues.append("The reply contains Actual result / Status columns. They were ignored: this application never accepts execution results from a reply.")
        seen = set()
        for n, cs in enumerate(rows, 1):
            rec = {hdr[i]: cs[i] for i in hdr if i < len(cs) and hdr[i] != "_ignored"}
            if not rec.get("scenario") and not rec.get("expected_result"):
                continue
            tid = (rec.get("test_id") or "").strip("` *")
            if not tid:
                tid = f"CL-{n:03d}"
                res.issues.append(f"Row {n}: no test id; assigned {tid}.")
            if tid in seen:
                res.issues.append(f"Duplicate test id {tid}; the later row was renamed {tid}-dup{n}.")
                tid = f"{tid}-dup{n}"
            seen.add(tid)
            sql = re.sub(r"^`+|`+$", "", (rec.get("validation_sql") or "").strip()).strip().rstrip(";")
            if (not sql or re.match(r"(?i)^(see|n/?a|none|-|tbd)\b", sql)) and tid in block_sql:
                sql = block_sql[tid]
            if sql and re.match(r"(?i)^(n/?a|none|-|tbd|see\b.*)$", sql):
                sql = ""
            ok = bool(sql) and is_read_only(sql)
            note = ""
            if sql and not ok:
                note = "Validation SQL is not a single read-only SELECT; it is kept as text but is not runnable here."
                res.issues.append(f"{tid}: validation SQL is not a read-only SELECT.")
            cat = rec.get("category", "").strip()
            if cat not in CATEGORIES:
                inferred = _infer_cat(cat, rec.get("scenario", ""))
                if inferred:
                    cat = inferred
                else:
                    res.issues.append(f"{tid}: category missing; set to Positive. Check it.")
                    cat = "Positive"
            prio = _norm_prio(rec.get("priority", ""))
            if not prio:
                res.issues.append(f"{tid}: priority missing; set to Medium.")
                prio = "Medium"
            res.cases.append(TestCase(tid, rec.get("scenario", ""), rec.get("preconditions", ""), rec.get("test_data", ""), rec.get("steps", ""), rec.get("expected_result", ""),
                                      priority=prio, category=cat, validation_sql=sql if ok else "", source=CLAUDE, notes=note or (f"SQL (not runnable): {sql}" if sql else "")))
    else:
        blocks = re.split(r"(?m)^#{2,4}\s*((?:TC|TEST)[-_ ]?\d+)\b[^\n]*\n", text or "")
        for i in range(1, len(blocks) - 1, 2):
            tid, body = blocks[i].upper().replace(" ", "-").replace("_", "-"), blocks[i + 1]
            def fld(*names):
                m = re.search(rf"(?im)^\s*[-*]?\s*\**(?:{'|'.join(names)})\**\s*[:\-]\s*(.+)$", body)
                return m.group(1).strip() if m else ""
            sql = block_sql.get(tid, "") or (re.search(r"```(?:sql)?\s*\n(.*?)```", body, re.S).group(1).strip().rstrip(";") if re.search(r"```(?:sql)?\s*\n(.*?)```", body, re.S) else "")
            ok = bool(sql) and is_read_only(sql)
            scen = fld("scenario", "test scenario", "title")
            if scen or fld("expected result", "expected"):
                res.cases.append(TestCase(tid, scen, fld("preconditions"), fld("test data", "data"), fld("steps", "execution steps"), fld("expected result", "expected"),
                                          priority=_norm_prio(fld("priority")) or "Medium", category=(lambda c: c if c in CATEGORIES else (_infer_cat(c, scen) or "Positive"))(fld("category", "test category")),
                                          validation_sql=sql if ok else "", source=CLAUDE, notes="" if ok or not sql else f"SQL (not runnable): {sql}"))
                if sql and not ok:
                    res.issues.append(f"{tid}: validation SQL is not a read-only SELECT.")
    if not res.cases:
        res.issues.append("No test cases could be recognised. Use a Markdown table with the header: Test ID | Scenario | Preconditions | Test data | Steps | Expected result | Validation SQL | Priority.")
    if find_execution_claims(text or "") or re.search(r"(?i)\ball (?:tests?|cases?) (?:pass|passed)\b|\btests? passed\b", text or ""):
        res.issues.append("The reply claims tests were run or passed. No test is marked as run: all imported cases are NOT_RUN until a person records a result.")
    return res


def merge(existing: list, new: list) -> list:
    ids = {c.test_id for c in existing}
    out = list(existing)
    for c in new:
        t = c.test_id
        while t in ids:
            t += "-b"
        ids.add(t)
        out.append(replace(c, test_id=t))
    return out


# ------------------------------------------------------------------------------------------------ export
def _csv_safe(v) -> str:
    s = "" if v is None else str(v)
    return "'" + s if s[:1] in ("=", "+", "-", "@") else s


def to_csv(cases) -> str:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(HEAD)
    for c in cases:
        w.writerow([_csv_safe(getattr(c, f)) for f in FIELDS])
    return buf.getvalue()


def to_xlsx(cases, missing_rules=()) -> bytes:
    from openpyxl import Workbook
    from openpyxl.worksheet.datavalidation import DataValidation
    from copilot.services.etl_document import _sheet
    wb = Workbook()
    fills = [{"PASS": "C6EFCE", "FAIL": "F8CBAD", "BLOCKED": "FFE699"}.get(c.status) for c in cases]
    ws = _sheet(wb, "Test cases", list(HEAD), [[getattr(c, f) for f in FIELDS] for c in cases], [10, 50, 34, 34, 44, 44, 30, 11, 10, 20, 60, 28, 40], fills, first=True)
    if cases:
        dv = DataValidation(type="list", formula1='"' + ",".join(STATUSES) + '"', allow_blank=False)
        ws.add_data_validation(dv)
        dv.add(f"H2:H{len(cases) + 1}")
    summ = {}
    for c in cases:
        summ.setdefault(c.category, {s: 0 for s in STATUSES})[c.status] += 1
    _sheet(wb, "Summary", ["Category", *STATUSES, "Total"], [(k, *v.values(), sum(v.values())) for k, v in summ.items()], [26, 10, 10, 10, 10, 10])
    _sheet(wb, "Missing business rules", ["Item"], [(m,) for m in missing_rules], [140])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


class TestGenService:
    __test__ = False

    def __init__(self, handoff: HandoffCenterService, audit: AuditService):
        self._hc, self._audit = handoff, audit

    def generate(self, **kw) -> GenResult:
        start = time.perf_counter()
        r = generate(**kw)
        self._audit.record(MODULE, "testgen_generate", STATUS_SUCCESS, (time.perf_counter() - start) * 1000)
        return r

    def create_prompt(self, story, criteria, requirement, structures, target, sql, rules, gen: GenResult):
        start = time.perf_counter()
        counts = {}
        for c in gen.cases:
            counts[c.category] = counts.get(c.category, 0) + 1
        req = (f"USER STORY:\n{story or 'not supplied'}\n\nREQUIREMENT:\n{requirement or 'not supplied'}\n\nACCEPTANCE CRITERIA:\n{criteria or 'not supplied'}\n\n"
               "DQ RULES:\n" + ("\n".join(f"- {r.rule_id} {r.rule_type} {r.table}.{r.column} {r.params}" for r in rules) or "none supplied") +
               f"\n\nThe application already generated {len(gen.cases)} deterministic cases ({', '.join(f'{k} {v}' for k, v in counts.items())}). Add cases that are missing; "
               "return a Markdown table: Test ID | Scenario | Preconditions | Test data | Steps | Expected result | Validation SQL | Priority | Category. "
               "Validation SQL must be a read-only SELECT. Do not assume a test has passed; do not invent actual results; flag missing business rules.\n\nMissing business rules found so far:\n"
               + ("\n".join(f"- {m}" for m in gen.missing_rules) or "none"))
        ctx = MetadataContext(target=tuple(table_meta_from_structure(s) for s in structures), origin="snowflake_information_schema" if structures else "none")
        try:
            p = self._hc.create_prompt("TEST_GENERATION", {"requirement": req, "logic": sql}, ctx)
        except Exception as exc:
            self._audit.record(MODULE, "testgen_prompt", "REJECTED", (time.perf_counter() - start) * 1000, getattr(exc, "error_category", "input"))
            raise
        self._audit.record(MODULE, "testgen_prompt", STATUS_SUCCESS, (time.perf_counter() - start) * 1000)
        return p

    def parse_reply(self, prompt, text: str, origin: bool = False) -> tuple:
        base = self._hc.submit_and_validate(prompt, text, origin)
        pr = parse_response(text)
        self._audit.record(MODULE, "testgen_parse", STATUS_SUCCESS if pr.cases else "FAILURE", 0, "none" if pr.cases else "response_format")
        return base, pr
