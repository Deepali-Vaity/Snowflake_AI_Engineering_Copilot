"""Deterministic data-quality considerations and read-only validation queries for an analysed ETL statement.

Everything is derived from the SQL text and the table metadata that was read; nothing is executed here and no result
is predicted. Validation queries are plain SELECT statements for a person to run (the app can only run a single approved
SELECT through the SQL Developer module).
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from copilot.services.etl_lineage import PASS_THROUGH, STMT_INSERT, STMT_MERGE, EtlModel
from copilot.services.etl_mapping import CERT_UNCERTAIN, MappingReport, _lookup

MAX_COLUMNS_PER_QUERY = 12


@dataclass(frozen=True)
class QualityItem:
    level: str            # warning | info
    area: str
    text: str
    basis: str            # where the statement comes from: "SQL" | "metadata" | "SQL + metadata"


@dataclass(frozen=True)
class ValidationQuery:
    key: str
    title: str
    purpose: str
    expectation: str
    sql: str


def ident(name: str) -> str:
    n = str(name)
    return n if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_$]*", n) else '"' + n.replace('"', '""') + '"'


def qualified(parts) -> str:
    return ".".join(ident(p) for p in str(parts).split(".") if p)


# ----------------------------------------------------------------------------------------------- data quality
def quality_items(model: EtlModel, mapping: MappingReport, structures, target_structure=None) -> list:
    items: list = []
    add = lambda lvl, area, text, basis: items.append(QualityItem(lvl, area, text, basis))
    tgt = target_structure or (_lookup(structures, mapping.target_name) if mapping.target_name else None)

    for r in mapping.rows:
        for n in r.type_notes:
            add("warning", "Type and nullability", f"{r.target_column}: {n}.", "SQL + metadata")
    for u in mapping.unmapped_target:
        if u.severity == "warning":
            add("warning", "Unloaded column", f"{u.column} ({u.data_type}): {u.message}.", "SQL + metadata")
    if mapping.uncertain:
        add("warning", "Uncertain mappings", f"{len(mapping.uncertain)} target column(s) have an uncertain mapping "
            f"({', '.join(r.target_column for r in mapping.uncertain[:8])}"
            f"{'...' if len(mapping.uncertain) > 8 else ''}). Confirm them before relying on this document.", "SQL")

    for j in model.joins:
        if j.kind == "COMMA":
            add("warning", "Joins", f"Implicit comma join to {j.table}: row multiplication depends entirely on WHERE conditions "
                "(a missing condition would create a cartesian product).", "SQL")
        elif j.kind == "CROSS":
            add("warning", "Joins", f"CROSS JOIN with {j.table} multiplies every row; confirm that is intended.", "SQL")
        elif not j.linked:
            add("warning", "Joins", f"Join to {j.table} has no ON/USING condition.", "SQL")
        st = _lookup(structures, j.table) if not j.table.startswith(("LATERAL", "(")) else None
        if st is not None and j.right_columns:
            pk = {p.upper() for p in st.primary_key}
            keys = set(j.right_columns)
            if pk and pk <= keys:
                add("info", "Joins", f"Join to {st.name.upper()} is on its declared primary key ({', '.join(sorted(pk))}), so it should "
                    "not multiply rows (Snowflake does not enforce primary keys).", "SQL + metadata")
            elif pk:
                add("warning", "Joins", f"Join to {st.name.upper()} uses {', '.join(sorted(keys))}, which is not its declared primary key "
                    f"({', '.join(sorted(pk))}); several rows may match one source row and duplicate output rows.", "SQL + metadata")
            else:
                add("warning", "Joins", f"{st.name.upper()} has no declared primary key, so the join on {', '.join(sorted(keys))} "
                    "cannot be shown to return at most one row per key.", "SQL + metadata")
        if j.kind == "LEFT":
            where = " ".join(f.text for f in model.filters if f.clause == "WHERE")
            pat = re.compile(rf"\b{re.escape(j.alias)}\.\w+", re.IGNORECASE)
            for m in pat.finditer(where):
                tail = where[m.end():m.end() + 12].upper()
                if not tail.lstrip().startswith("IS NULL") and "IS NULL" not in where[max(0, m.start() - 4):m.end() + 12].upper():
                    add("warning", "Joins", f"WHERE filters on {m.group(0)} from a LEFT JOIN: rows without a match are discarded, "
                        "which makes the join behave like an INNER JOIN.", "SQL")
                    break

    for f in model.filters:
        if f.clause in ("WHERE", "HAVING", "QUALIFY", "MERGE ON") or f.clause.startswith("WHEN"):
            add("info", "Filters", f"{f.clause}: {f.text}. Rows that do not satisfy it do not reach the target.", "SQL")
    if model.distinct:
        add("info", "Granularity", "SELECT DISTINCT removes duplicate output rows; check it is not hiding a join fan-out.", "SQL")
    if model.group_by:
        add("info", "Granularity", f"Output is aggregated by {', '.join(model.group_by)}; the target grain follows these columns.", "SQL")
    if model.union_branches > 1:
        add("info", "Granularity", f"The SELECT combines {model.union_branches} UNION branches; UNION (without ALL) also removes duplicates.", "SQL")
    if tgt is not None and tgt.primary_key and model.kind == STMT_INSERT:
        add("warning", "Keys", f"{tgt.name.upper()} declares a primary key ({', '.join(tgt.primary_key)}), but Snowflake does not enforce it "
            "and a plain INSERT adds duplicates if the source has duplicate keys or the load is re-run.", "SQL + metadata")
    if model.kind == STMT_MERGE and model.merge_keys:
        add("info", "Keys", f"MERGE matches on {', '.join(model.merge_keys)}; several source rows per key can make the result "
            "nondeterministic or raise an error.", "SQL")
    if tgt is not None and tgt.primary_key and _direct_single_source(model, mapping, tgt) is None:
        add("info", "Reconciliation", "Key-based reconciliation queries (missing keys, value differences) were not generated: they need exactly "
            "one source table and every target primary key column loaded unchanged from it"
            + (" (here the key is not loaded from the SQL, for example an identity column)." if any(
                u.column in {p.upper() for p in tgt.primary_key} for u in mapping.unmapped_target) else "."), "SQL + metadata")
    nulls = [r.target_column for r in mapping.rows if r.target_nullable is False and r.kind not in PASS_THROUGH]
    if nulls:
        add("info", "Nullability", f"Derived columns that are NOT NULL in the target: {', '.join(nulls)}. A CASE without ELSE, a LEFT JOIN "
            "miss or a failed conversion would produce NULL and the load would fail.", "SQL + metadata")
    for r in mapping.rows:
        if "CAST" in r.functions or "TRY_CAST" in r.functions or any(f.startswith("TO_") for f in r.functions):
            add("info", "Conversions", f"{r.target_column} converts types ({', '.join(r.functions)}); check rejected or NULL values "
                "(TRY_CAST and TRY_TO_* return NULL instead of failing).", "SQL")
    return items


# ----------------------------------------------------------------------------------------------- validation queries
def _direct_single_source(model: EtlModel, mapping: MappingReport, tgt):
    """When exactly one source table feeds the target and the target PK is loaded straight from it, return
    (source table, [(target col, source col) of the PK], [(target col, source col) of other direct columns])."""
    srcs = list(dict.fromkeys(model.source_tables))
    if len(srcs) != 1 or tgt is None or not tgt.primary_key:
        return None
    direct = {}
    for r in mapping.rows:
        if r.kind in PASS_THROUGH and len(r.source_columns) == 1 and r.certainty != CERT_UNCERTAIN:
            tcol, scol = r.target_column, r.source_columns[0].rsplit(".", 1)[1]
            if r.source_columns[0].rsplit(".", 1)[0] == srcs[0]:
                direct[tcol] = scol
    pk = [p.upper() for p in tgt.primary_key]
    if not all(p in direct for p in pk):
        return None
    return srcs[0], [(p, direct[p]) for p in pk], [(t, s) for t, s in direct.items() if t not in pk]


def validation_queries(model: EtlModel, mapping: MappingReport, structures, target_structure=None) -> list:
    out: list = []
    tgt = target_structure or (_lookup(structures, mapping.target_name) if mapping.target_name else None)
    tname = qualified(tgt.qualified) if tgt else (qualified(mapping.target_name) if mapping.target_name else "")
    srcs = list(dict.fromkeys(model.source_tables))
    filtering = bool(model.filters or model.joins or model.group_by or model.distinct or model.union_branches > 1)

    if tname and srcs:
        cols = ", ".join([f"(SELECT COUNT(*) FROM {tname}) AS target_rows"] +
                         [f"(SELECT COUNT(*) FROM {qualified(s)}) AS source_rows_{i}" for i, s in enumerate(srcs, 1)])
        out.append(ValidationQuery(
            "V1", "Row counts: source tables vs target", "Compare the size of the target with each source table.",
            "Equal counts are expected only when the SQL does not filter, join, aggregate or deduplicate rows. "
            + ("This SQL does (see the filter and join sections), so a difference is not by itself an error."
               if filtering else "This SQL has no filter, join or aggregation, so large differences deserve investigation.")
            + " Source order: " + ", ".join(f"source_rows_{i} = {s}" for i, s in enumerate(srcs, 1)) + ".",
            f"SELECT {cols}"))
    if tgt is not None and tgt.primary_key:
        pk = ", ".join(ident(c) for c in tgt.primary_key)
        out.append(ValidationQuery(
            "V2", "Duplicate keys in the target", f"Find duplicate values of the declared primary key ({', '.join(tgt.primary_key)}).",
            "Zero rows expected. Snowflake does not enforce primary keys, so duplicates are possible.",
            f"SELECT {pk}, COUNT(*) AS duplicate_count FROM {tname} GROUP BY {pk} HAVING COUNT(*) > 1 "
            "ORDER BY duplicate_count DESC LIMIT 100"))
    risky = [r for r in mapping.rows if r.kind not in PASS_THROUGH or r.type_notes or r.uncertain]
    if tname and risky:
        sel = ["COUNT(*) AS total_rows"] + [f"COUNT_IF({ident(r.target_column)} IS NULL) AS {ident(r.target_column + '_nulls')}"
                                            for r in risky[:MAX_COLUMNS_PER_QUERY]]
        out.append(ValidationQuery(
            "V3", "NULL profile of derived or doubtful columns",
            "Count NULLs in the target columns that are computed, converted or have an uncertain mapping.",
            "Compare with the intended rules: for example, a CASE without ELSE yields NULL for unlisted values.",
            f"SELECT {', '.join(sel)} FROM {tname}"))
    ds = _direct_single_source(model, mapping, tgt)
    if ds:
        src, pk, others = ds
        s, t = qualified(src), tname
        on = " AND ".join(f"s.{ident(sc)} = t.{ident(tc)}" for tc, sc in pk)
        pk_s = ", ".join(f"s.{ident(sc)}" for _, sc in pk)
        note = ("The SQL filters rows, so source rows without a target row are expected for the excluded rows."
                if model.filters else "No filter is present, so zero is expected.")
        out.append(ValidationQuery(
            "V4", "Source keys missing from the target", "Count source rows whose key has no row in the target.", note,
            f"SELECT COUNT(*) AS source_rows_not_in_target FROM {s} s WHERE NOT EXISTS (SELECT 1 FROM {t} t WHERE {on})"))
        on_t = on
        out.append(ValidationQuery(
            "V5", "Target keys with no source row", "Count target rows whose key does not exist in the source.",
            "Zero expected unless the target also receives rows from other loads.",
            f"SELECT COUNT(*) AS target_rows_not_in_source FROM {t} t WHERE NOT EXISTS (SELECT 1 FROM {s} s WHERE {on_t})"))
        if others:
            sel = ", ".join(f"COUNT_IF(NOT EQUAL_NULL(s.{ident(sc)}, t.{ident(tc)})) AS {ident(tc + '_diffs')}"
                            for tc, sc in others[:MAX_COLUMNS_PER_QUERY])
            out.append(ValidationQuery(
                "V6", "Pass-through column reconciliation",
                "For rows present on both sides, count columns whose value differs (NULL-safe).",
                "Zero expected for columns copied without change. Columns with type conversion may legitimately differ in formatting.",
                f"SELECT COUNT(*) AS matched_rows, {sel} FROM {s} s JOIN {t} t ON {on}"))
    n = 7
    for j in model.joins:
        st = _lookup(structures, j.table) if not j.table.startswith(("LATERAL", "(")) else None
        if st is not None and j.right_columns and j.kind not in ("CROSS", "COMMA"):
            k = ", ".join(ident(c) for c in j.right_columns)
            out.append(ValidationQuery(
                f"V{n}", f"Join fan-out check: {st.name.upper()}", f"Find values of the join key ({', '.join(j.right_columns)}) that occur "
                f"more than once in {st.name.upper()}.", "Zero rows expected if each source row should match at most one row.",
                f"SELECT {k}, COUNT(*) AS rows_per_key FROM {qualified(st.qualified)} GROUP BY {k} HAVING COUNT(*) > 1 "
                "ORDER BY rows_per_key DESC LIMIT 100"))
            n += 1
    for r in [r for r in mapping.rows if "CASE" in r.functions][:3]:
        c = ident(r.target_column)
        out.append(ValidationQuery(
            f"V{n}", f"Value distribution: {r.target_column}", "List the values produced by a conditional expression.",
            "Check every value is one the business rule allows, and look for NULL (a CASE without a matching branch).",
            f"SELECT {c}, COUNT(*) AS rows_with_value FROM {tname} GROUP BY {c} ORDER BY rows_with_value DESC LIMIT 50"))
        n += 1
    return out
