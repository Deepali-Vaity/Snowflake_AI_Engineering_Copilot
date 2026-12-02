"""Deterministic root-cause candidates, evidence queries, RCA report and Claude prompt for failed DQ rules.

Vocabulary used everywhere: OBSERVED evidence (facts returned by Snowflake or read from metadata/SQL), POTENTIAL causes (hypotheses
this module derives by fixed rules), CONFIRMED causes (only when a PERSON confirms one with a note) and RECOMMENDED actions (proposals
that always need review and approval). A matching pattern is never a confirmation. No data is modified and no UPDATE/DELETE is generated.
"""
from __future__ import annotations

import io
import re
from dataclasses import dataclass, field

from copilot.services.dq_engine import (
    ACCEPTED_VALUES, DATE_VALIDITY, ERROR, FAIL, MIN_MAX, NOT_NULL, REF_INTEGRITY, ROW_COUNT, SRC_TGT, UNIQUE, DqRule, build_sql,
    results_csv,
)
from copilot.services.etl_checks import ident, qualified
from copilot.utils.redaction import redact_text

POTENTIAL, CONFIRMED, REJECTED = "POTENTIAL", "CONFIRMED_BY_REVIEWER", "REJECTED_BY_REVIEWER"
SENTINELS = {"-1", "0", "-999", "999", "9999", "99999", "-9999", "1900-01-01", "1970-01-01", "9999-12-31", "0001-01-01", "N/A", "NA",
             "NULL", "UNKNOWN", "TBD", "?", ""}
ALWAYS_NOTE = ("No data was or will be modified automatically. Any correction must be a reviewed change with a backup / Time Travel check "
               "and explicit approval.")
DISCLAIMER = ("A potential cause is a hypothesis derived by fixed rules from the evidence listed. A matching pattern or correlation does not "
              "confirm a root cause; only a person can confirm one, after validating it.")


@dataclass
class Evidence:
    eid: str
    source: str            # DQ result | Snowflake metadata | Sample rows | SQL analysis | Evidence query | Query history
    text: str


@dataclass
class Candidate:
    cid: str
    category: str          # TRANSFORMATION | SOURCE_DATA | JOIN | NULL_HANDLING | DATATYPE | LOAD_PROCESS | DEFINITION
    title: str
    explanation: str
    rules: tuple
    checks: tuple          # ((text, True|False|None), ...)  None = could not be evaluated (evidence missing)
    validation_sql: tuple = ()
    actions: tuple = ()
    status: str = POTENTIAL
    note: str = ""

    @property
    def matched(self) -> int:
        return sum(1 for _, ok in self.checks if ok is True)

    @property
    def total(self) -> int:
        return len(self.checks)

    @property
    def evidence_for(self) -> list:
        return [t for t, ok in self.checks if ok is True]

    @property
    def evidence_against(self) -> list:
        return [t for t, ok in self.checks if ok is False]

    @property
    def missing(self) -> list:
        return [t for t, ok in self.checks if ok is None]


@dataclass
class RcaAnalysis:
    observed: list = field(default_factory=list)
    candidates: list = field(default_factory=list)
    missing: list = field(default_factory=list)


def _vals(rows, idx=0) -> list:
    return [("" if r[idx] is None else str(r[idx])) for r in rows if r]


def _row(mapping, col):
    return next((r for r in (mapping.rows if mapping else []) if r.target_column == col.upper()), None)


def _first_dml(other, *kinds) -> bool:
    return any(k in kinds for k, _ in (other or ()))


def analyze(results, rules, structures=(), model=None, mapping=None, other=(), samples=None, evidence=None) -> RcaAnalysis:
    """``samples``: rule_id -> [(label, cols, rows, msg)]; ``evidence``: rule_id -> [(label, cols, rows)] from evidence queries."""
    samples, evidence = samples or {}, evidence or {}
    out, cands, seq = RcaAnalysis(), [], [0]
    n_ev = [0]

    def obs(src, text):
        n_ev[0] += 1
        out.observed.append(Evidence(f"E{n_ev[0]}", src, text))

    def add(cat, title, expl, rids, checks, sql=(), actions=()):
        seq[0] += 1
        cands.append(Candidate(f"C{seq[0]}", cat, title, expl, tuple(rids), tuple(checks), tuple(sql),
                               tuple(actions) + (ALWAYS_NOTE,)))

    failed = [r for r in results if r.status in (FAIL, ERROR)]
    for r in failed:
        if r.status == ERROR:
            obs("DQ result", f"Rule {r.rule_id} ({r.rule_type}) could not be evaluated: {r.message}")
        else:
            obs("DQ result", f"Rule {r.rule_id} ({r.rule_type}) on {r.table}.{r.column or '*'}: {r.failed_rows:,} of {r.total_rows:,} row(s) "
                f"failed ({r.failure_pct}%), checked {r.executed_at} UTC. Query id {r.query_id or 'n/a'}.")
    if model is not None:
        obs("SQL analysis", f"Transformation SQL: {model.kind} into {model.target or 'unknown'}; {len(model.joins)} join(s) "
            f"({', '.join(j.kind for j in model.joins) or 'none'}), {len(model.filters)} filter clause(s).")
    elif any(True for _ in failed):
        out.missing.append("Transformation SQL was not supplied, so transformation, join and NULL-handling causes could not be assessed.")

    for r in failed:
        rule = rules.get(r.rule_id)
        if rule is None or r.status != FAIL:
            continue
        col = (rule.column.split(",")[0] or "").upper()
        tbl = qualified(rule.table)
        in_target = bool(mapping and mapping.target_name and rule.table.upper().endswith(mapping.target_name))
        m_ = model if in_target else None
        mrow = _row(mapping, col) if mapping and mapping.target_name and rule.table.upper().endswith(mapping.target_name) else None
        smp = samples.get(r.rule_id) or []
        sidx = next((i for i, cn in enumerate(smp[0][1]) if str(cn).upper() == col), 0) if smp and smp[0][2] else 0
        sample_vals = _vals(smp[0][2], sidx) if smp and smp[0][2] else []
        for label, cols_, rows_, msg in smp:
            if rows_:
                obs("Sample rows", f"{rule.rule_id}: {len(rows_)} sample row(s) of '{label}' (columns {', '.join(map(str, cols_))}).")
            elif msg:
                obs("Sample rows", f"{rule.rule_id}: sample query failed: {msg}")
        ev = evidence.get(r.rule_id) or []
        evd = {lbl: (c, rw) for lbl, c, rw in ev}
        for lbl, c, rw in ev:
            if rw:
                obs("Evidence query", f"{rule.rule_id}: {lbl}: " + "; ".join(f"{k}={v}" for k, v in zip(c, rw[0])))
        sql_known = m_ is not None
        ty = rule.rule_type

        if ty == NOT_NULL:
            no_branch_ev = [rw for lbl, (c, rw) in evd.items() if lbl.startswith("Source values matching no CASE branch")]
            unmatched = no_branch_ev[0] if no_branch_ev else []
            src_null = next((int(rw[0][1]) for lbl, (c, rw) in evd.items() if lbl.startswith("NULLs in source") and rw), None)
            if mrow is None and sql_known:
                add("LOAD_PROCESS", "Column is not populated by the supplied SQL", f"{col} does not appear in the load, so it stays NULL / default.",
                    [r.rule_id], [(f"{col} is absent from the INSERT/MERGE mapping", mapping is not None and not any(x.target_column == col for x in mapping.rows)),
                                  ("a column default or identity exists", None)])
            if mrow is not None:
                has_else = bool(re.search(r"\bELSE\b", mrow.transformation, re.I))
                add("TRANSFORMATION", f"CASE/conditional expression can return NULL for {col}",
                    "A conditional expression without ELSE (or with NULL branches) yields NULL when no branch matches.", [r.rule_id],
                    [(f"{col} is computed by a CASE/IFF expression", mrow.kind == "CASE"), ("the CASE has no ELSE branch", (not has_else) if mrow.kind == "CASE" else False),
                     ("source values exist that match no CASE branch (evidence query: " + ", ".join(str(r[0]) for r in unmatched[:4]) + ")" if unmatched else
                      "source values that match no CASE branch (evidence query)", (bool(unmatched) if no_branch_ev else None) if mrow.kind == "CASE" else None)])
                src_nullable = []
                for s in mrow.source_columns:
                    st = next((x for x in structures if x.qualified.upper() == s.rsplit(".", 1)[0]), None)
                    c = st.column(s.rsplit(".", 1)[1]) if st else None
                    src_nullable.append(bool(c and c.nullable))
                add("SOURCE_DATA", f"NULLs originate in the source column(s) of {col}", "The load copies or derives the column from nullable source data.",
                    [r.rule_id], [("the source column is nullable in metadata", any(src_nullable) if src_nullable else None),
                                  ("the source column really contains NULLs (evidence query)", None if src_null is None else src_null > 0),
                                  (f"the mapping is {mrow.certainty}", mrow.certainty != "UNCERTAIN" or None)],
                    sql=[f"SELECT COUNT(*) AS rows_checked, COUNT_IF({ident(s.rsplit('.', 1)[1])} IS NULL) AS null_rows FROM {qualified(s.rsplit('.', 1)[0])}"
                         for s in mrow.source_columns[:3]])
                left = [j for j in m_.joins if j.kind in ("LEFT", "RIGHT", "FULL") and any(s.startswith(j.table) for s in mrow.source_columns)] if m_ else []
                add("JOIN", f"Unmatched outer-join rows give NULL {col}", "A LEFT/FULL join leaves the joined table's columns NULL when no match exists.",
                    [r.rule_id], [(f"{col} is taken from the outer-joined table(s) " + ", ".join(j.table.split('.')[-1] for j in left), bool(left)),
                                  ("unmatched keys exist (evidence query)", None)])
                add("DATATYPE", f"Failed conversion returns NULL for {col}", "TRY_* conversions and NULLIF return NULL instead of an error.", [r.rule_id],
                    [(f"the expression uses {', '.join(f for f in mrow.functions if f.startswith('TRY_') or f == 'NULLIF')}",
                      any(f.startswith("TRY_") or f == "NULLIF" for f in mrow.functions)), ("sample source values that fail conversion", None)])
            if not sql_known:
                add("SOURCE_DATA", f"NULL values already present for {col}", "Without the transformation SQL the origin of the NULLs cannot be traced.",
                    [r.rule_id], [("transformation SQL supplied", False), ("source column checked for NULLs", None if src_null is None else src_null > 0)])

        elif ty == UNIQUE:
            keys = {c.strip().upper() for c in rule.column.split(",")}
            fan = []
            if m_:
                for j in m_.joins:
                    st = next((x for x in structures if x.qualified.upper() == j.table), None)
                    pk = {p.upper() for p in st.primary_key} if st else set()
                    if j.right_columns and j.kind not in ("CROSS",) and not (pk and pk <= set(j.right_columns)):
                        fan.append(j)
            add("JOIN", "Join fan-out duplicates rows", "A join on columns that are not unique in the joined table returns several rows per source row.",
                [r.rule_id], [("a join is present in the SQL", bool(m_ and m_.joins) if sql_known else None),
                              ("a join key is not the declared primary key of the joined table: " + ", ".join(j.table.split('.')[-1] for j in fan), bool(fan) if sql_known else None),
                              ("the joined table really has duplicate keys (evidence query)", None)],
                sql=[f"SELECT {', '.join(ident(c) for c in j.right_columns)}, COUNT(*) AS rows_per_key FROM {qualified(j.table)} GROUP BY "
                     f"{', '.join(ident(c) for c in j.right_columns)} HAVING COUNT(*) > 1 LIMIT 100" for j in fan[:3] if '(' not in j.table])
            src_dups = next((int(rw[0][1]) for lbl, (c, rw) in evd.items() if lbl.startswith("Duplicates in source") and rw), None)
            add("SOURCE_DATA", "Duplicates already exist in the source", "The source holds the same key more than once and the load copies them.", [r.rule_id],
                [("duplicate keys found in a source table (evidence query)", None if src_dups is None else src_dups > 0)])
            add("LOAD_PROCESS", "Load is not idempotent (re-run or overlapping loads)", "A plain INSERT without TRUNCATE/DELETE adds rows again on every run.", [r.rule_id],
                [("the statement is a plain INSERT", (m_.kind == "INSERT") if sql_known else None),
                 ("no TRUNCATE/DELETE step in the supplied script", (not _first_dml(other, "TRUNCATE", "DELETE")) if sql_known else None),
                 ("load history shows several runs (query history)", None)])
            pk = next((s.primary_key for s in structures if s.qualified.upper().endswith(rule.table.upper().split('.', 1)[-1])), ())
            add("DEFINITION", "The UNIQUE rule may not describe a real key", "The checked columns might not be unique by design.", [r.rule_id],
                [(f"rule columns differ from the declared primary key {tuple(pk)}", (keys != {p.upper() for p in pk}) if pk else None)])

        elif ty == ACCEPTED_VALUES:
            acc = {str(v).strip().upper() for v in rule.params.get("values", [])}
            variants = [v for v in sample_vals if v.strip().upper() in acc]
            add("SOURCE_DATA", "Case or whitespace variants of accepted values", "Values differ only by letter case or surrounding spaces.", [r.rule_id],
                [("failing values equal an accepted value after TRIM/UPPER: " + ", ".join(sorted(set(variants))[:5]), bool(variants) if sample_vals else None)],
                sql=[f"SELECT {ident(col)}, COUNT(*) AS n FROM {tbl} WHERE {ident(col)} IS NOT NULL GROUP BY {ident(col)} ORDER BY n DESC LIMIT 50"])
            new = [v for v in sample_vals if v.strip().upper() not in acc]
            add("SOURCE_DATA", "New or unexpected category values", "The source delivers values that the rule's list does not know.", [r.rule_id],
                [("failing values not explained by case/whitespace: " + ", ".join(sorted(set(new))[:5]), bool(new) if sample_vals else None),
                 ("the accepted list is current (business confirmation)", None)])
            add("TRANSFORMATION", f"Transformation produces off-list values for {col}", "A CASE/mapping in the SQL emits a value outside the list.", [r.rule_id],
                [(f"{col} is derived (not copied) in the SQL", (mrow.kind not in ("DIRECT", "RENAME")) if mrow else None)])

        elif ty == MIN_MAX:
            sent = [v for v in sample_vals if v.strip() in SENTINELS]
            add("SOURCE_DATA", "Sentinel or placeholder values", "Values such as -1, 0, 9999 often mean 'unknown' in source systems.", [r.rule_id],
                [("failing sample values include sentinels: " + ", ".join(sorted(set(sent))[:5]), bool(sent) if sample_vals else None)])
            scale = [n for x in (mrow.type_notes if mrow else ()) for n in [x] if "scale" in x or "overflow" in x]
            add("DATATYPE", "Precision, scale or unit conversion", "A narrower type, rounding or a unit change moves values outside the range.", [r.rule_id],
                [("metadata notes report narrowing: " + "; ".join(scale), bool(scale) if mrow else None), ("units of source and target are the same", None)])
            add("TRANSFORMATION", f"Calculation for {col} can leave the range", "An arithmetic expression or default produces out-of-range values.", [r.rule_id],
                [(f"{col} is computed by {mrow.kind if mrow else 'an unknown expression'}", (mrow.kind not in ("DIRECT", "RENAME")) if mrow else None)])

        elif ty == DATE_VALIDITY:
            sent = [v for v in sample_vals if v[:10] in SENTINELS]
            iso = [v for v in sample_vals if not re.match(r"^\d{4}-\d{2}-\d{2}", v)]
            add("SOURCE_DATA", "Sentinel dates", "Placeholder dates such as 1900-01-01 or 9999-12-31 in the source.", [r.rule_id],
                [("failing sample values include sentinel dates: " + ", ".join(sorted(set(sent))[:4]), bool(sent) if sample_vals else None)])
            add("DATATYPE", "Text dates in a different format", "Strings that are not YYYY-MM-DD fail TRY_TO_DATE without an explicit format.", [r.rule_id],
                [("failing sample values are not ISO formatted: " + ", ".join(sorted(set(iso))[:4]), bool(iso) if sample_vals else None),
                 ("the rule has an explicit date_format", bool(rule.params.get("date_format")))])
            add("TRANSFORMATION", "Time-zone or date arithmetic in the SQL", "CONVERT_TIMEZONE, DATEADD or TO_DATE can move values across the limit.", [r.rule_id],
                [("the SQL applies date functions to the column: " + ", ".join(f for f in (mrow.functions if mrow else ()) if f.startswith(("TO_", "DATE", "CONVERT", "TRY_TO"))),
                  any(f.startswith(("TO_", "DATE", "CONVERT", "TRY_TO")) for f in mrow.functions) if mrow else None)])

        elif ty == REF_INTEGRITY:
            ref_t, ref_c = rule.params.get("ref_table", ""), rule.params.get("ref_column", "")
            ct = next((x for x in structures if x.qualified.upper().endswith(rule.table.upper().split('.', 1)[-1])), None)
            pt = next((x for x in structures if x.qualified.upper().endswith(ref_t.upper().split('.', 1)[-1])), None)
            cc, pc = (ct.column(col) if ct else None), (pt.column(ref_c) if pt else None)
            mism = bool(cc and pc and cc.data_type.upper() != pc.data_type.upper())
            add("DATATYPE", "Child and parent key types differ", "Comparing different types can hide matches (e.g. text vs number, padding).", [r.rule_id],
                [(f"types differ: {cc.display_type if cc else '?'} vs {pc.display_type if pc else '?'}", mism if (cc and pc) else None)])
            ws = [v for v in sample_vals if v != v.strip() or v != v.upper()]
            add("SOURCE_DATA", "Key formatting differences (whitespace / case)", "Orphans may match a parent key after trimming or case folding.", [r.rule_id],
                [("orphan sample values contain spaces or lower case: " + ", ".join(sorted(set(ws))[:4]), bool(ws) if sample_vals else None)])
            parent_rows = next((int(rw[0][0]) for lbl, (c, rw) in evd.items() if lbl.startswith("Parent table") and rw), None)
            add("LOAD_PROCESS", "Parent rows are missing or loaded later (load order)", "The child was loaded before, or without, its parent rows.", [r.rule_id],
                [("the parent table is empty or small (evidence query)", None if parent_rows is None else parent_rows == 0),
                 ("the parent load applies a filter", None)])
            add("DEFINITION", "Orphans are legitimate or the parent is incomplete by design", "Some child keys may belong to a different parent set.", [r.rule_id],
                [("business confirmation of the intended relationship", None)])

        elif ty in (ROW_COUNT, SRC_TGT):
            res = r.extra or {}
            filt = [f for f in (m_.filters if m_ else ()) if f.clause in ("WHERE", "QUALIFY", "HAVING")]
            inner = [j for j in (m_.joins if m_ else ()) if j.kind == "INNER"]
            add("TRANSFORMATION", "Filters in the SQL exclude source rows", "Rows that fail a WHERE/HAVING condition never reach the target.", [r.rule_id],
                [("the SQL has filter conditions: " + "; ".join(f.text[:60] for f in filt[:2]), bool(filt) if sql_known else None)])
            add("JOIN", "Inner joins drop unmatched rows", "An INNER JOIN removes source rows without a partner.", [r.rule_id],
                [("the SQL has INNER joins: " + ", ".join(j.table.split('.')[-1] for j in inner), bool(inner) if sql_known else None)])
            add("JOIN", "Join fan-out inflates the target", "Duplicate join keys multiply rows.", [r.rule_id],
                [("target has more rows than source", (res.get("target_rows") or 0) > (res.get("source_rows") or 0) if "target_rows" in res else None)])
            add("LOAD_PROCESS", "Load incomplete, stale or still running", "The target may not have been reloaded since the source changed.", [r.rule_id],
                [("recent load history supplied", None)])
            if ty == SRC_TGT:
                mm = res.get("mismatched")
                add("DATATYPE", "Compared columns differ by type, rounding or trimming", "Equal-looking values can differ after conversion.", [r.rule_id],
                    [(f"{mm} source row(s) have different compared values", (mm > 0) if isinstance(mm, int) else None)])
    if not cands and failed:
        out.missing.append("No rule-based candidate could be derived; more evidence (sample rows, SQL, evidence queries) is needed.")
    supported = {rid for c in cands if c.matched for rid in c.rules}
    for r in failed:
        if r.status == FAIL and r.rule_id not in supported:
            todo = [t for c in cands if r.rule_id in c.rules for t in c.missing][:3]
            out.missing.append(f"{r.rule_id}: no hypothesis is supported by the evidence collected so far" + (f"; still to check: {'; '.join(todo)}" if todo else ""))
    kept = [c for c in cands if c.matched]
    cands = kept
    cands.sort(key=lambda c: (-c.matched, c.total - c.matched - len(c.missing), c.cid))
    for c in cands:
        out.missing += [f"{c.cid} ({c.title}): {m}" for m in c.missing]
    out.candidates = cands
    out.missing = list(dict.fromkeys(out.missing))
    return out


# --------------------------------------------------------------------------------------------- evidence queries
def evidence_queries(rule: DqRule, result, structures=(), mapping=None) -> list:
    """Read-only SELECTs that gather additional facts for a failed rule: [(label, sql)]."""
    out, col = [], (rule.column.split(",")[0] or "")
    p = rule.params or {}
    mrow = _row(mapping, col) if mapping and rule.table.upper().endswith(getattr(mapping, "target_name", "") or "~") else None
    if rule.rule_type == NOT_NULL and mrow:
        for s in mrow.source_columns[:2]:
            t, c = s.rsplit(".", 1)
            out.append((f"NULLs in source column {s}", f"SELECT COUNT(*) AS rows_checked, COUNT_IF({ident(c)} IS NULL) AS null_rows FROM {qualified(t)}"))
    if rule.rule_type == NOT_NULL and mrow and mrow.kind == "CASE" and mrow.source_columns:
        lits = re.findall(r"WHEN\s+('(?:[^']|'')*'|\d+(?:\.\d+)?)", mrow.transformation, re.I)
        t, c = mrow.source_columns[0].rsplit(".", 1)
        if lits:
            out.append((f"Source values matching no CASE branch in {c} (raw values; the CASE may normalise them first)",
                        f"SELECT {ident(c)}, COUNT(*) AS rows_with_value FROM {qualified(t)} WHERE {ident(c)} IS NOT NULL AND {ident(c)} NOT IN ({', '.join(lits[:50])}) "
                        f"GROUP BY {ident(c)} ORDER BY rows_with_value DESC LIMIT 20"))
    if rule.rule_type == UNIQUE and mapping:
        for t in list(dict.fromkeys(s.rsplit(".", 1)[0] for r in mapping.rows for s in r.source_columns))[:3]:
            st = next((x for x in structures if x.qualified.upper() == t), None)
            keys = [c.strip() for c in rule.column.split(",")]
            if st and all(st.has_column(k) for k in keys):
                out.append((f"Duplicates in source {t}", build_sql(DqRule("EV", UNIQUE, t, ",".join(keys))).count_sql))
    if rule.rule_type == REF_INTEGRITY:
        out.append((f"Parent table {p.get('ref_table')} size", f"SELECT COUNT(*) AS parent_rows, COUNT(DISTINCT {ident(p['ref_column'])}) AS distinct_keys "
                                                                f"FROM {qualified(p['ref_table'])}"))
    if rule.rule_type in (MIN_MAX, DATE_VALIDITY, ACCEPTED_VALUES) and col:
        out.append((f"Value profile of {col}", f"SELECT MIN({ident(col)}) AS min_value, MAX({ident(col)}) AS max_value, "
                                                f"COUNT(DISTINCT {ident(col)}) AS distinct_values, COUNT_IF({ident(col)} IS NULL) AS null_rows FROM {qualified(rule.table)}"))
    return out[:4]


# --------------------------------------------------------------------------------------------------- reports
def regression_tests(results, rules) -> list:
    return [f"Re-run rule {r.rule_id} ({r.rule_type} on {r.table}.{r.column or '*'}) after the fix and require status PASS; keep it in the regression suite."
            for r in results if r.status == FAIL]


def build_report(run, analysis: RcaAnalysis, decisions=None, samples=None, reply=None, requirement: str = "", generated_at: str = "") -> str:
    decisions = decisions or {}
    cands = []
    for c in analysis.candidates:
        st, note = decisions.get(c.cid, (c.status, c.note))
        cands.append((c, st, note))
    fails = [r for r in run.results if r.status == FAIL]
    errs = [r for r in run.results if r.status == ERROR]
    L = ["# Data Quality and Root Cause Analysis Report", "", f"- Run: {run.run_id} started {run.started_at} UTC",
         f"- Generated: {generated_at or run.started_at} UTC", f"- Rules: {len(run.results)} | PASS {sum(r.status == 'PASS' for r in run.results)} | "
         f"FAIL {len(fails)} | ERROR {len(errs)} | SKIPPED {sum(r.status == 'SKIPPED' for r in run.results)}", "", f"> {DISCLAIMER}", "",
         "## 1. Summary", ""]
    L += [f"- Business requirement (user supplied): {redact_text(requirement)[:500]}" if requirement.strip() else "- Business requirement: not supplied."]
    L += [f"- {len(fails)} rule(s) failed; {len(analysis.candidates)} potential cause(s) were derived; "
          f"{sum(1 for _, s, _ in cands if s == CONFIRMED)} confirmed by a reviewer.", "",
          "## 2. Observed evidence", "", "Facts returned by Snowflake or read from metadata and SQL.", "",
          "| Rule | Table | Column | Type | Total | Failed | Passed | Failure % | Status | Executed (UTC) |", "|---|---|---|---|---|---|---|---|---|---|"]
    for r in run.results:
        L.append(f"| {r.rule_id} | {r.table} | {r.column} | {r.rule_type} | {r.total_rows if r.total_rows is not None else 'n/a'} | "
                 f"{r.failed_rows if r.failed_rows is not None else 'n/a'} | {r.passed_rows if r.passed_rows is not None else 'n/a'} | "
                 f"{r.failure_pct if r.failure_pct is not None else 'n/a'} | {r.status}{' - ' + r.message[:80] if r.message else ''} | {r.executed_at} |")
    L.append("")
    L += [f"- **{e.eid}** [{e.source}] {redact_text(e.text)}" for e in analysis.observed] + [""]
    for rid, parts in (samples or {}).items():
        for label, cols, rows, msg in parts:
            if rows:
                L += [f"Sample ({rid}: {label}) - real rows from Snowflake, included only because you chose to include them:", "",
                      "| " + " | ".join(map(str, cols)) + " |", "|" + "---|" * len(cols)] + \
                     ["| " + " | ".join(redact_text(str(v)).replace("|", "\\|") for v in row) + " |" for row in rows[:20]] + [""]
    L += ["## 3. Potential causes (hypotheses, ranked by matched checks)", ""]
    pot = [(c, s, n) for c, s, n in cands if s != CONFIRMED]
    if pot:
        L += ["| ID | Category | Hypothesis | Rules | Evidence indicators | Status |", "|---|---|---|---|---|---|"]
        L += [f"| {c.cid} | {c.category} | {c.title} | {', '.join(c.rules)} | {c.matched} of {c.total} checks matched | {s} |" for c, s, n in pot]
        L.append("")
        for c, s, n in pot:
            L += [f"### {c.cid}. {c.title}", c.explanation, ""] + [f"- Observed support: {t}" for t in c.evidence_for] + \
                 [f"- Evidence against: {t}" for t in c.evidence_against] + [f"- Not yet checked: {t}" for t in c.missing] + [""]
    else:
        L += ["None derived.", ""]
    L += ["## 4. Confirmed causes", ""]
    conf = [(c, n) for c, s, n in cands if s == CONFIRMED]
    L += [f"- **{c.cid} {c.title}** - confirmed by a reviewer. Note: {redact_text(n) or '(no note)'}" for c, n in conf] or \
         ["None. No cause has been confirmed. A correlation or matching pattern is not a confirmation."]
    L += ["", "## 5. Evidence still missing", ""] + [f"- {m}" for m in analysis.missing] + ([] if analysis.missing else ["- None listed."])
    L += ["", "## 6. Recommended corrective actions (proposals; none has been applied)", ""]
    acts = list(dict.fromkeys(a for c, s, n in pot[:5] for a in c.actions)) or [ALWAYS_NOTE]
    L += [f"- {a}" for a in acts] + [""]
    L += ["## 7. Validation SQL (read-only; not executed unless you ran it)", ""]
    for c, s, n in pot[:6]:
        for q in c.validation_sql:
            L += [f"-- {c.cid}", "```sql", q + ";", "```"]
    L += ["", "## 8. Regression tests to add", ""] + [f"- {t}" for t in regression_tests(run.results, None)] + [""]
    if reply is not None:
        L += ["## 9. Manually supplied Claude analysis (MANUALLY PROVIDED CLAUDE RESPONSE, not verified)", "", reply, ""]
    L += ["---", "Generated by the Snowflake AI Engineering Copilot from Snowflake results and fixed rules; no AI was called. Review before sharing."]
    return "\n".join(L)


def build_workbook(run, analysis: RcaAnalysis, decisions=None) -> bytes:
    from openpyxl import Workbook
    from copilot.services.etl_document import _sheet
    decisions = decisions or {}
    wb = Workbook()
    _sheet(wb, "Results", ["Rule ID", "Table", "Column", "Rule type", "Total rows", "Failed rows", "Passed rows", "Failure %", "Executed (UTC)",
                           "Status", "Query id", "Message"],
           [(r.rule_id, r.table, r.column, r.rule_type, r.total_rows, r.failed_rows, r.passed_rows, r.failure_pct, r.executed_at, r.status,
             r.query_id, r.message) for r in run.results], [14, 36, 20, 28, 12, 12, 12, 10, 22, 10, 38, 50],
           [("F8CBAD" if r.status in (FAIL, ERROR) else None) for r in run.results], first=True)
    _sheet(wb, "Observed evidence", ["ID", "Source", "Evidence"], [(e.eid, e.source, redact_text(e.text)) for e in analysis.observed], [8, 20, 120])
    _sheet(wb, "Potential causes", ["ID", "Category", "Hypothesis", "Rules", "Checks matched", "Checks total", "Status", "Reviewer note", "Not yet checked"],
           [(c.cid, c.category, c.title, ", ".join(c.rules), c.matched, c.total, decisions.get(c.cid, (c.status, ""))[0], decisions.get(c.cid, ("", ""))[1],
             "; ".join(c.missing)) for c in analysis.candidates], [7, 16, 60, 24, 10, 10, 24, 40, 80])
    _sheet(wb, "Missing evidence", ["Item"], [(m,) for m in analysis.missing], [140])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# -------------------------------------------------------------------------------------------- Claude handoff
def prompt_inputs(requirement, source, target, run, analysis, sql="", samples_text="", logs="") -> dict:
    fails = [r for r in run.results if r.status in (FAIL, ERROR)]
    rules_txt = "\n".join(f"- {r.rule_id} {r.rule_type} {r.table}.{r.column}: status {r.status}, {r.failed_rows} of {r.total_rows} rows failed "
                          f"({r.failure_pct}%), executed {r.executed_at} UTC{(' - ' + r.message) if r.message else ''}" for r in fails)
    incident = (f"Source table: {source or 'not supplied'}\nTarget table: {target or 'not supplied'}\n\nFailed DQ rules (actual Snowflake results):\n{rules_txt}\n\n"
                "Transformation SQL:\n" + (sql or "not supplied") + "\n\nQuestions to answer: 1 What exactly failed? 2 Which columns are affected? 3 Likely technical cause? "
                "4 Could the transformation be responsible? 5 Could source data be responsible? 6 Could join conditions cause duplicates? 7 Could NULL handling cause "
                "failures? 8 Could datatype conversion be involved? 9 Evidence for each hypothesis? 10 Further validation required? 11 Safest corrective action? "
                "12 Regression tests to add?\nNever recommend destructive corrections without explicit justification and approval.")
    hyp = "\n".join(f"- {c.cid} [{c.category}] {c.title}: {c.matched} of {c.total} checks matched (APP-GENERATED HYPOTHESIS, not confirmed)" for c in analysis.candidates[:8])
    evidence = ("Observed execution evidence:\n" + "\n".join(f"- [{e.source}] {e.text}" for e in analysis.observed[:40]) +
                (f"\n\nSample records (real Snowflake rows, redacted):\n{samples_text}" if samples_text else "\n\nSample records: not included.") +
                (f"\n\nLogs / query results supplied:\n{logs}" if logs else "") + (f"\n\nHypotheses derived by fixed rules in this application:\n{hyp}" if hyp else ""))
    return {"requirement": requirement or "Investigate the failed data quality rules.", "incident": incident, "evidence": evidence}


_ROOT_CONFIRMED = re.compile(r"(?i)\broot cause\b[^.\n]{0,40}\b(is|was|has been)\s+(now\s+)?(confirmed|proven|verified)\b|\bconfirmed root cause\b")


def reply_warnings(text: str) -> list:
    """Extra checks for a pasted RCA reply (the general contract is checked by the handoff validator)."""
    from copilot.services.review_validator import find_execution_claims
    out = []
    if _ROOT_CONFIRMED.search(text or ""):
        out.append("The reply calls a root cause confirmed. Causes here are hypotheses until a person confirms them with evidence.")
    claims = find_execution_claims(text or "")
    if claims:
        out.append(f"The reply claims SQL was run or validated ({len(claims)} statement(s)); Claude cannot run SQL.")
    return out
