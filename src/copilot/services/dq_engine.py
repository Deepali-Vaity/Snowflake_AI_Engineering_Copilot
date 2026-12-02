"""Data-quality rules: validated definitions -> generated SELECT-only SQL -> execution -> results -> local storage.

Every query is generated from a validated rule (identifiers checked, literals escaped), passed through the AST read-only guard,
and executed with the shared SnowflakeService (row cap + timeout). Results are what Snowflake returned; an error is reported as an
error, never as a pass. Nothing here modifies data.
"""
from __future__ import annotations

import csv
import io
import json
import math
import re
import time
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path

from copilot.services.audit_service import STATUS_FAILURE, STATUS_SUCCESS, AuditService
from copilot.services.etl_checks import ident, qualified
from copilot.services.safe_sql import SQLValidationError, validate_read_only_sql
from copilot.services.snowflake_service import SnowflakeService, SnowflakeServiceError
from copilot.utils.helpers import new_id, utc_now_iso

MODULE = "data_quality"
NOT_NULL, UNIQUE, ACCEPTED_VALUES, REF_INTEGRITY = "NOT_NULL", "UNIQUE", "ACCEPTED_VALUES", "REFERENTIAL_INTEGRITY"
MIN_MAX, DATE_VALIDITY, ROW_COUNT, SRC_TGT = "MIN_MAX_RANGE", "DATE_VALIDITY", "ROW_COUNT_RECONCILIATION", "SOURCE_TARGET_RECONCILIATION"
RULE_TYPES = (NOT_NULL, UNIQUE, ACCEPTED_VALUES, REF_INTEGRITY, MIN_MAX, DATE_VALIDITY, ROW_COUNT, SRC_TGT)
PASS, FAIL, ERROR, SKIPPED = "PASS", "FAIL", "ERROR", "SKIPPED"
MAX_SAMPLE = 50
_ID = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]*$")
_RID = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
_NUM = re.compile(r"^-?\d+(\.\d+)?$")
RESULT_FIELDS = ("rule_id", "table", "column", "rule_type", "total_rows", "failed_rows", "passed_rows", "failure_pct",
                 "executed_at", "status", "query_id", "duration_ms", "message")


@dataclass
class DqRule:
    rule_id: str
    rule_type: str
    table: str                              # checked table (the target for reconciliation rules): [DB.]SCHEMA.TABLE
    column: str = ""                        # column, or comma-separated columns for UNIQUE
    params: dict = field(default_factory=dict)
    description: str = ""


@dataclass
class RuleSql:
    count_sql: str
    samples: tuple = ()                     # ((label, sql), ...)


@dataclass
class DqResult:
    rule_id: str
    table: str
    column: str
    rule_type: str
    total_rows: int | None
    failed_rows: int | None
    passed_rows: int | None
    failure_pct: float | None
    executed_at: str
    status: str
    query_id: str = ""
    duration_ms: float = 0.0
    message: str = ""
    extra: dict = field(default_factory=dict)

    def row(self) -> dict:
        return {k: getattr(self, k) for k in RESULT_FIELDS}


@dataclass
class DqRun:
    run_id: str
    started_at: str
    rules: list
    results: list
    tolerance_note: str = "A rule passes when failure_pct <= params.max_failure_pct (default 0)."

    @property
    def failed(self) -> list:
        return [r for r in self.results if r.status == FAIL]


# ------------------------------------------------------------------------------------------------ validation
def _parts_ok(name: str) -> bool:
    parts = (name or "").split(".")
    return 2 <= len(parts) <= 3 and all(_ID.match(p) for p in parts)


def _lookup(structures, table: str):
    want = [p.upper() for p in table.split(".")]
    hits = [s for s in structures if [s.database.upper(), s.schema.upper(), s.name.upper()][-len(want):] == want]
    return hits[0] if len(hits) == 1 else None


def _cols(rule: DqRule) -> list:
    return [c.strip() for c in rule.column.split(",") if c.strip()]


def _pairs(items) -> list:
    """['A:B', 'C'] -> [('A','B'), ('C','C')] (source:target)."""
    out = []
    for it in items or []:
        s, _, t = str(it).partition(":")
        out.append((s.strip(), (t or s).strip()))
    return out


def _is_num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) or (isinstance(v, str) and bool(_NUM.match(v.strip())))


def _is_date(v) -> bool:
    try:
        date.fromisoformat(str(v).strip())
        return True
    except ValueError:
        return False


def validate_rule(rule: DqRule, structures=()) -> list:
    """Problems that stop a rule from being run (empty list = valid)."""
    bad, p = [], rule.params or {}
    if not _RID.match(rule.rule_id or ""):
        bad.append("Rule id must be 1-40 letters, digits, '-' or '_'.")
    if rule.rule_type not in RULE_TYPES:
        return bad + [f"Unknown rule type {rule.rule_type!r}."]
    if not _parts_ok(rule.table):
        bad.append("Table must be SCHEMA.TABLE or DATABASE.SCHEMA.TABLE with plain identifiers.")
    cols = _cols(rule)
    needs_col = rule.rule_type in (NOT_NULL, UNIQUE, ACCEPTED_VALUES, REF_INTEGRITY, MIN_MAX, DATE_VALIDITY)
    if needs_col and not cols:
        bad.append("A column is required for this rule type.")
    if rule.rule_type != UNIQUE and len(cols) > 1:
        bad.append("Only UNIQUE accepts several columns.")
    bad += [f"Invalid column name {c!r}." for c in cols if not _ID.match(c)]
    tgt = _lookup(structures, rule.table) if structures and _parts_ok(rule.table) else None
    if tgt is not None:
        bad += [f"Column {c} not found in {tgt.qualified}." for c in cols if _ID.match(c) and not tgt.has_column(c)]
    mp = p.get("max_failure_pct", 0)
    if not _is_num(mp) or not 0 <= float(mp) <= 100:
        bad.append("max_failure_pct must be a number from 0 to 100.")
    t = rule.rule_type
    if t == ACCEPTED_VALUES:
        vals = p.get("values")
        if not isinstance(vals, (list, tuple)) or not vals or len(vals) > 200:
            bad.append("ACCEPTED_VALUES needs 1-200 values.")
        elif any(re.search(r"[\x00-\x1f]", str(v)) or len(str(v)) > 200 for v in vals):
            bad.append("Accepted values must be printable text up to 200 characters.")
    elif t == MIN_MAX:
        lo, hi = p.get("min"), p.get("max")
        if lo in (None, "") and hi in (None, ""):
            bad.append("Give a minimum, a maximum, or both.")
        bad += [f"{n} must be a number." for n, v in (("min", lo), ("max", hi)) if v not in (None, "") and not _is_num(v)]
        if not bad and lo not in (None, "") and hi not in (None, "") and float(lo) > float(hi):
            bad.append("min must not be greater than max.")
    elif t == DATE_VALIDITY:
        for n in ("min_date", "max_date"):
            if p.get(n) not in (None, "") and not _is_date(p[n]):
                bad.append(f"{n} must be YYYY-MM-DD.")
        if p.get("date_format") and not re.fullmatch(r"[A-Za-z0-9 /:.\-,]{1,40}", str(p["date_format"])):
            bad.append("date_format contains unsupported characters.")
    elif t == REF_INTEGRITY:
        if not _parts_ok(p.get("ref_table", "")):
            bad.append("ref_table must be SCHEMA.TABLE or DATABASE.SCHEMA.TABLE.")
        if not _ID.match(str(p.get("ref_column", ""))):
            bad.append("ref_column is required.")
    elif t in (ROW_COUNT, SRC_TGT):
        if not _parts_ok(p.get("source_table", "")):
            bad.append("source_table must be SCHEMA.TABLE or DATABASE.SCHEMA.TABLE.")
        if t == SRC_TGT:
            keys, cmp_ = _pairs(p.get("key_columns")), _pairs(p.get("compare_columns"))
            if not keys:
                bad.append("key_columns is required (use 'SRC_COL:TGT_COL' when the names differ).")
            if any(not (_ID.match(a) and _ID.match(b)) for a, b in keys + cmp_):
                bad.append("Key and compare column names must be plain identifiers.")
            if len(cmp_) > 30:
                bad.append("At most 30 compare columns.")
    return bad


# ----------------------------------------------------------------------------------------------- SQL generation
def lit(v, force_text: bool = False) -> str:
    s = str(v).strip() if not force_text else str(v)
    if not force_text and _NUM.match(s):
        return s
    return "'" + s.replace("\\", "\\\\").replace("'", "''") + "'"


def _is_temporal(structures, table, col) -> bool:
    st = _lookup(structures, table) if structures else None
    c = st.column(col) if st else None
    return bool(c and (c.data_type.upper().startswith(("DATE", "TIMESTAMP"))))


def build_sql(rule: DqRule, structures=(), sample_limit: int = 10) -> RuleSql:
    """Generate the count query (columns total_rows, failed_rows, ...) and sample queries for a VALID rule."""
    n = max(1, min(int(sample_limit), MAX_SAMPLE))
    t, p, cols = qualified(rule.table), rule.params or {}, _cols(rule)
    c = ident(cols[0]) if cols else ""
    ty = rule.rule_type
    if ty == NOT_NULL:
        return RuleSql(f"SELECT COUNT(*) AS total_rows, COUNT_IF({c} IS NULL) AS failed_rows FROM {t}",
                       (("rows with NULL", f"SELECT * FROM {t} WHERE {c} IS NULL LIMIT {n}"),))
    if ty == UNIQUE:
        cl = ", ".join(ident(x) for x in cols)
        return RuleSql(f"SELECT (SELECT COUNT(*) FROM {t}) AS total_rows, COALESCE((SELECT SUM(n) FROM (SELECT COUNT(*) AS n FROM {t} "
                       f"GROUP BY {cl} HAVING COUNT(*) > 1)), 0) AS failed_rows",
                       (("duplicated keys", f"SELECT {cl}, COUNT(*) AS duplicate_count FROM {t} GROUP BY {cl} HAVING COUNT(*) > 1 "
                                            f"ORDER BY duplicate_count DESC LIMIT {n}"),))
    if ty == ACCEPTED_VALUES:
        vals = ", ".join(lit(v, force_text=True) if not all(_NUM.match(str(x).strip()) for x in p["values"]) else lit(v)
                         for v in p["values"])
        bad = f"{c} IS NOT NULL AND {c} NOT IN ({vals})"
        return RuleSql(f"SELECT COUNT(*) AS total_rows, COUNT_IF({bad}) AS failed_rows FROM {t}",
                       (("values outside the accepted list", f"SELECT {c}, COUNT(*) AS rows_with_value FROM {t} WHERE {bad} "
                                                             f"GROUP BY {c} ORDER BY rows_with_value DESC LIMIT {n}"),))
    if ty == MIN_MAX:
        conds = []
        if p.get("min") not in (None, ""):
            conds.append(f"{c} < {lit(p['min'])}")
        if p.get("max") not in (None, ""):
            conds.append(f"{c} > {lit(p['max'])}")
        bad = f"{c} IS NOT NULL AND ({' OR '.join(conds)})"
        return RuleSql(f"SELECT COUNT(*) AS total_rows, COUNT_IF({bad}) AS failed_rows FROM {t}",
                       (("out-of-range rows", f"SELECT * FROM {t} WHERE {bad} LIMIT {n}"),))
    if ty == DATE_VALIDITY:
        fmt = f", {lit(p['date_format'], True)}" if p.get("date_format") else ""
        temporal = _is_temporal(structures, rule.table, cols[0]) and not fmt
        d = f"CAST({c} AS DATE)" if temporal else f"TRY_TO_DATE(TO_VARCHAR({c}){fmt})"       # TRY_TO_DATE rejects DATE/TIMESTAMP arguments
        conds = [f"{d} IS NULL"]
        if p.get("min_date"):
            conds.append(f"{d} < DATE {lit(p['min_date'], True)}")
        if p.get("max_date"):
            conds.append(f"{d} > DATE {lit(p['max_date'], True)}")
        if p.get("allow_future") is False:
            conds.append(f"{d} > CURRENT_DATE()")
        bad = f"{c} IS NOT NULL AND ({' OR '.join(conds)})"
        return RuleSql(f"SELECT COUNT(*) AS total_rows, COUNT_IF({bad}) AS failed_rows FROM {t}",
                       (("invalid or out-of-range dates", f"SELECT * FROM {t} WHERE {bad} LIMIT {n}"),))
    if ty == REF_INTEGRITY:
        rt, rc = qualified(p["ref_table"]), ident(p["ref_column"])
        orphan = f"c.{c} IS NOT NULL AND NOT EXISTS (SELECT 1 FROM {rt} p WHERE p.{rc} = c.{c})"
        return RuleSql(f"SELECT (SELECT COUNT(*) FROM {t}) AS total_rows, (SELECT COUNT(*) FROM {t} c WHERE {orphan}) AS failed_rows",
                       (("orphan key values", f"SELECT c.{c}, COUNT(*) AS orphan_rows FROM {t} c WHERE {orphan} GROUP BY c.{c} "
                                              f"ORDER BY orphan_rows DESC LIMIT {n}"),))
    s = qualified(p["source_table"])
    if ty == ROW_COUNT:
        return RuleSql(f"SELECT (SELECT COUNT(*) FROM {s}) AS total_rows, ABS((SELECT COUNT(*) FROM {s}) - (SELECT COUNT(*) FROM {t})) "
                       f"AS failed_rows, (SELECT COUNT(*) FROM {s}) AS source_rows, (SELECT COUNT(*) FROM {t}) AS target_rows")
    keys, cmp_ = _pairs(p["key_columns"]), _pairs(p.get("compare_columns"))
    on = " AND ".join(f"EQUAL_NULL(s.{ident(a)}, t.{ident(b)})" for a, b in keys)
    diff = " OR ".join(f"NOT EQUAL_NULL(s.{ident(a)}, t.{ident(b)})" for a, b in cmp_) or "FALSE"
    missing = f"NOT EXISTS (SELECT 1 FROM {t} t WHERE {on})"
    mism = f"EXISTS (SELECT 1 FROM {t} t WHERE {on}) AND NOT EXISTS (SELECT 1 FROM {t} t WHERE {on} AND NOT ({diff}))"
    kl = ", ".join(f"s.{ident(a)}" for a, _ in keys)
    return RuleSql(f"SELECT (SELECT COUNT(*) FROM {s}) AS total_rows, (SELECT COUNT(*) FROM {s} s WHERE {missing}) + "
                   f"(SELECT COUNT(*) FROM {s} s WHERE {mism}) AS failed_rows, (SELECT COUNT(*) FROM {s} s WHERE {missing}) AS missing_in_target, "
                   f"(SELECT COUNT(*) FROM {s} s WHERE {mism}) AS mismatched",
                   (("source rows missing in target", f"SELECT {kl} FROM {s} s WHERE {missing} LIMIT {n}"),
                    ("source rows whose compared columns differ", f"SELECT {kl} FROM {s} s WHERE {mism} LIMIT {n}")))


def suggest_rules(structure) -> list:
    """Deterministic starting rules from real metadata: NOT NULL columns and the declared primary key."""
    out = []
    pk = {c.upper() for c in structure.primary_key}
    qn = f"{structure.database}.{structure.schema}.{structure.name}"
    for c in structure.columns:
        if not c.nullable and not c.is_identity or c.name.upper() in pk:
            out.append(DqRule(f"NN_{structure.name}_{c.name}"[:40], NOT_NULL, qn, c.name, {}, "Column is NOT NULL / part of the key in metadata"))
    if pk:
        out.append(DqRule(f"UQ_{structure.name}"[:40], UNIQUE, qn, ",".join(structure.primary_key), {},
                          "Declared primary key (informational in Snowflake, not enforced)"))
    return out


# --------------------------------------------------------------------------------------------------- engine
def _int(v):
    try:
        return int(v) if v is not None else None
    except (TypeError, ValueError):
        return None


class DqEngine:
    def __init__(self, snowflake: SnowflakeService, audit: AuditService, store: "DqStore | None" = None):
        self._sf, self._audit, self.store = snowflake, audit, store

    def query(self, sql: str, max_rows: int = 100):
        """Run one generated query: AST read-only guard first, then the shared executor (cap + timeout)."""
        validate_read_only_sql(sql)
        return self._sf.execute_select(sql, max_rows=max_rows)

    def run_rule(self, rule: DqRule, structures=()) -> DqResult:
        now = utc_now_iso()
        base = dict(rule_id=rule.rule_id, table=rule.table.upper(), column=rule.column.upper(), rule_type=rule.rule_type, executed_at=now)
        problems = validate_rule(rule, structures)
        if problems:
            return DqResult(**base, total_rows=None, failed_rows=None, passed_rows=None, failure_pct=None, status=SKIPPED,
                            message="Rule not run: " + " ".join(problems))
        try:
            res = self.query(build_sql(rule, structures).count_sql, max_rows=2)
        except (SnowflakeServiceError, SQLValidationError) as exc:
            return DqResult(**base, total_rows=None, failed_rows=None, passed_rows=None, failure_pct=None, status=ERROR,
                            message=getattr(exc, "message", str(exc)))
        if not res.rows:
            return DqResult(**base, total_rows=None, failed_rows=None, passed_rows=None, failure_pct=None, status=ERROR,
                            message="Snowflake returned no row for the check.", query_id=res.query_id)
        d = {str(k).lower(): v for k, v in zip(res.columns, res.rows[0])}
        total, failed = _int(d.get("total_rows")), _int(d.get("failed_rows"))
        if total is None or failed is None:
            return DqResult(**base, total_rows=None, failed_rows=None, passed_rows=None, failure_pct=None, status=ERROR,
                            message="Snowflake did not return total_rows and failed_rows.", query_id=res.query_id)
        pct = round(100.0 * failed / total, 4) if total else 0.0
        limit = float((rule.params or {}).get("max_failure_pct", 0) or 0)
        status = PASS if pct <= limit else FAIL
        msg = "0 rows were checked, so this pass is vacuous." if total == 0 else ""
        extra = {k: v for k, v in d.items() if k not in ("total_rows", "failed_rows")}
        return DqResult(**base, total_rows=total, failed_rows=failed, passed_rows=max(total - failed, 0), failure_pct=pct, status=status,
                        query_id=res.query_id, duration_ms=round(res.duration_ms, 1), message=msg, extra=extra)

    def run(self, rules, structures=()) -> DqRun:
        start = time.perf_counter()
        run = DqRun(new_id("dq"), utc_now_iso(), list(rules), [])
        seen = set()
        for r in run.rules:
            if r.rule_id in seen:
                run.results.append(DqResult(r.rule_id, r.table.upper(), r.column.upper(), r.rule_type, None, None, None, None, utc_now_iso(),
                                            SKIPPED, message="Duplicate rule id; not run."))
                continue
            seen.add(r.rule_id)
            run.results.append(self.run_rule(r, structures))
        bad = any(x.status == ERROR for x in run.results)
        self._audit.record(MODULE, "dq_run", STATUS_FAILURE if bad else STATUS_SUCCESS, (time.perf_counter() - start) * 1000,
                           "query" if bad else "none")
        if self.store is not None:
            self.store.save(run)
        return run

    def samples(self, rule: DqRule, structures=(), limit: int = 10) -> list:
        """[(label, columns, rows, message)] of real failing records. Only for valid rules; errors are returned, not hidden."""
        if validate_rule(rule, structures):
            return []
        out = []
        for label, sql in build_sql(rule, structures, limit).samples:
            try:
                r = self.query(sql, max_rows=max(1, min(limit, MAX_SAMPLE)))
                out.append((label, tuple(r.columns), tuple(r.rows), ""))
            except (SnowflakeServiceError, SQLValidationError) as exc:
                out.append((label, (), (), getattr(exc, "message", str(exc))))
        return out


# --------------------------------------------------------------------------------------------------- storage
class DqStore:
    """Local storage of DQ runs under outputs/dq_results/<run_id>/ (rule definitions and counts only, no row data)."""

    def __init__(self, outputs_dir: Path):
        self.root = Path(outputs_dir) / "dq_results"

    def save(self, run: DqRun) -> Path:
        folder = self.root / run.run_id
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "run.json").write_text(json.dumps({"run_id": run.run_id, "started_at": run.started_at,
                                                      "rules": [asdict(r) for r in run.rules],
                                                      "results": [asdict(r) for r in run.results]}, indent=1, default=str), encoding="utf-8")
        (folder / "results.csv").write_text(results_csv(run.results), encoding="utf-8", newline="")
        return folder

    def list_runs(self) -> list:
        return sorted((p.name for p in self.root.glob("dq*") if (p / "run.json").exists()), reverse=True) if self.root.exists() else []

    def load(self, run_id: str) -> DqRun:
        if not re.fullmatch(r"[A-Za-z0-9_-]+", run_id or ""):
            raise ValueError("Invalid run id.")
        d = json.loads((self.root / run_id / "run.json").read_text(encoding="utf-8"))
        return DqRun(d["run_id"], d["started_at"], [DqRule(**r) for r in d["rules"]], [DqResult(**r) for r in d["results"]])


def _csv_safe(v):
    s = "" if v is None else str(v)
    return "'" + s if s[:1] in ("=", "+", "-", "@") and not _NUM.match(s) else s


def results_csv(results) -> str:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(RESULT_FIELDS)
    for r in results:
        w.writerow([_csv_safe(r.row()[k]) for k in RESULT_FIELDS])
    return buf.getvalue()
