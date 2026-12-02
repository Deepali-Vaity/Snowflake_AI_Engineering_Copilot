"""ETL technical documentation: Markdown document, Excel source-to-target mapping and SQL reference file.

Provenance is stated for every section. Nothing is described as confirmed unless a PERSON recorded a decision, and manual
explanations (typed or pasted from a Claude reply) are labelled as supplied, never as verified.
"""
from __future__ import annotations

import io
import re
from dataclasses import dataclass, field

from copilot.services.etl_checks import QualityItem, ValidationQuery, quality_items, validation_queries
from copilot.services.etl_lineage import STMT_INSERT, STMT_MERGE, EtlModel
from copilot.services.etl_mapping import (
    CERT_DERIVED, CERT_DIRECT, CERT_UNCERTAIN, REVIEW_CONFIRMED, REVIEW_NONE, MappingReport, _lookup,
)
from copilot.services.sql_structure import format_sql

INFERENCE_NOTICE = ("Mappings in this document are INFERRED from the SQL text and the table metadata read from Snowflake. "
                    "They are not confirmed mappings. Only a row marked 'Confirmed by reviewer' has been checked by a person.")
SRC_SQL, SRC_META, SRC_BOTH = "derived from the SQL", "read from Snowflake metadata", "derived from the SQL and Snowflake metadata"
SRC_USER = "supplied by the user (not verified)"


@dataclass
class EtlDocData:
    sql: str
    model: EtlModel
    mapping: MappingReport
    structures: list
    generated_at: str
    target_structure: object | None = None
    business_requirement: str = ""
    existing_doc: str = ""
    other_statements: tuple = ()
    metadata_errors: tuple = ()               # (table, category, exact message)
    metadata_loaded_at: str = ""
    explanations: dict = field(default_factory=dict)      # target column -> manually supplied text
    explanation_origin: str = ""                          # e.g. "MANUALLY PROVIDED CLAUDE RESPONSE (handoff X; origin confirmed by user)"
    open_questions: tuple = ()
    quality: list = field(default_factory=list)
    queries: list = field(default_factory=list)

    def __post_init__(self):
        if not self.quality:
            self.quality = quality_items(self.model, self.mapping, self.structures, self.target_structure)
        if not self.queries:
            self.queries = validation_queries(self.model, self.mapping, self.structures, self.target_structure)


# ------------------------------------------------------------------------------------------------ helpers
def _c(v) -> str:
    return " ".join(str(v if v is not None else "").split()).replace("|", "\\|")


def _table(headers, rows) -> list:
    return ["| " + " | ".join(headers) + " |", "|" + "|".join("---" for _ in headers) + "|"] + \
           ["| " + " | ".join(_c(x) for x in r) + " |" for r in rows] + [""]


def _short(qualified: str) -> str:
    return ".".join(qualified.split(".")[-2:])


def _doc_mentions(existing: str, known: set) -> list:
    found = {m.group(0).upper() for m in re.finditer(r"\b[A-Za-z_][A-Za-z0-9_]*\.[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)?\b",
                                                      existing or "")}
    out = []
    for f in sorted(found):
        parts = f.split(".")
        if any(parts[-2:] == k.split(".")[-2:] for k in known):
            continue
        if re.fullmatch(r"\d+\.\d+(\.\d+)?", f) or parts[-1] in ("MD", "SQL", "PY", "TXT", "XLSX", "DOCX", "CSV"):
            continue
        out.append(f)
    return out[:20]


def _pk_text(st) -> str:
    return ", ".join(st.primary_key) if st and st.primary_key else "none declared"


# ------------------------------------------------------------------------------------------------ markdown
def build_markdown(d: EtlDocData) -> str:
    m, mp = d.model, d.mapping
    tgt = d.target_structure or (_lookup(d.structures, mp.target_name) if mp.target_name else None)
    srcs = list(dict.fromkeys(m.source_tables))
    counts = mp.counts()
    L = [f"# ETL Technical Documentation: {mp.target_name or 'target not identified'}", "",
         f"- Generated: {d.generated_at} UTC",
         f"- Statement analysed: {m.kind}" + (f" into {mp.target_name}" if mp.target_name else ""),
         f"- Snowflake metadata read at: {d.metadata_loaded_at or 'not read'}",
         "", f"> **{INFERENCE_NOTICE}**", ""]

    L += ["## 1. Business objective", "", f"_Source: {SRC_USER}._", ""]
    L += [f"> {_c(d.business_requirement)}" if d.business_requirement.strip() else
          "Not provided. The application does not infer a business purpose from SQL.", ""]

    L += ["## 2. Technical objective", "", f"_Source: {SRC_SQL}._", ""]
    bits = [f"{m.kind} statement that loads {len(mp.rows)} column(s) into **{mp.target_name or 'an unidentified target'}**"]
    bits.append(f"from {len(srcs)} source table(s)" + (f" ({', '.join(_short(s) for s in srcs)})" if srcs else ""))
    if m.joins:
        bits.append(f"using {len(m.joins)} join(s)")
    if m.filters:
        bits.append(f"restricted by {len(m.filters)} filter condition(s)")
    if m.group_by:
        bits.append(f"aggregated by {', '.join(m.group_by)}")
    L += [", ".join(bits) + ".", ""]
    if m.kind == STMT_MERGE:
        L += [f"It upserts on {', '.join(m.merge_keys) or '(keys not identified)'}.", ""]
    L += [f"Column-mapping basis: {mp.basis}.", ""]

    L += ["## 3. Source systems", "", f"_Source: {SRC_META}._", ""]
    systems = sorted({".".join(s.split(".")[:2]) for s in srcs if s.count(".") >= 2})
    L += [("Snowflake: " + ", ".join(systems) + ".") if systems else "Snowflake (database and schema not resolved).",
          "Systems upstream of Snowflake (applications, files, feeds) cannot be discovered from SQL or metadata and are not stated.", ""]

    L += ["## 4. Source tables", "", f"_Source: {SRC_BOTH}._", ""]
    rows = []
    used_cols = {}
    for r in mp.rows:
        for s in r.source_columns:
            used_cols.setdefault(s.rsplit(".", 1)[0], set()).add(s.rsplit(".", 1)[1])
    aliases = {}
    for al, t in m.table_aliases:
        aliases.setdefault(t, []).append(al)
    for s in srcs:
        st = _lookup(d.structures, s)
        rows.append((s, st.table_type if st else "metadata not loaded", ", ".join(aliases.get(s, [])) or "-",
                     f"{st.row_count:,}" if st and st.row_count is not None else "n/a", len(st.columns) if st else "n/a",
                     len(used_cols.get(s, ())), _pk_text(st) if st else "n/a"))
    L += _table(["Table", "Type", "Alias", "Rows (Snowflake metadata, approximate)", "Columns", "Columns used", "Primary key (declared)"], rows) \
        if rows else ["No source tables were identified.", ""]
    for name, cat, msg in d.metadata_errors:
        L.append(f"- **Metadata not loaded for {name}** ({cat}): {msg}")
    if m.ctes:
        L += ["", f"Common table expressions in the SQL: {', '.join(m.ctes)} (intermediate, not stored)."]
    L.append("")

    L += ["## 5. Target tables", "", f"_Source: {SRC_BOTH}._", ""]
    if tgt is not None:
        L += _table(["Table", "Type", "Rows (approximate)", "Columns", "Columns loaded by this SQL", "Primary key (declared)"],
                    [(tgt.qualified.upper(), tgt.table_type, f"{tgt.row_count:,}" if tgt.row_count is not None else "n/a",
                      len(tgt.columns), len(mp.rows), _pk_text(tgt))])
    else:
        L += [f"Target **{mp.target_name or 'not identified'}**: metadata not available"
              + ("; the object may not exist yet." if m.kind in ("CREATE TABLE AS SELECT", "CREATE VIEW") else "."), ""]

    L += ["## 6. Column mapping", "", f"_Source: {SRC_BOTH}. {INFERENCE_NOTICE}_", "",
          f"- {CERT_DIRECT}: {counts[CERT_DIRECT]}   {CERT_DERIVED}: {counts[CERT_DERIVED]}   UNCERTAIN: {counts[CERT_UNCERTAIN]}   "
          f"UNMAPPED target columns: {counts['UNMAPPED']}", ""]
    L += _table(["#", "Target column", "Type", "Null", "Source column(s)", "Transformation (SQL)", "Certainty", "Reviewer"],
                [(i, r.target_column + (" (PK)" if r.target_pk else ""), r.target_type or "n/a",
                  {True: "Y", False: "N", None: "?"}[r.target_nullable],
                  "; ".join(_short(s) for s in r.source_columns) or "(none: constant or unresolved)",
                  r.transformation if r.kind not in ("DIRECT",) else "direct copy", r.certainty, r.review)
                 for i, r in enumerate(mp.rows, 1)])
    L += ["### Uncertain mappings", ""]
    if mp.uncertain:
        for r in mp.uncertain:
            L.append(f"- **{r.target_column}**: " + "; ".join(r.reasons or ("see transformation",)) + "  **NEEDS CONFIRMATION**")
        L.append("")
    else:
        L += ["None were found by the parser. That does not make the mappings confirmed.", ""]
    L += ["### Target columns not loaded by this SQL", ""]
    L += _table(["Column", "Type", "Severity", "Note"], [(u.column, u.data_type, u.severity, u.message) for u in mp.unmapped_target]) \
        if mp.unmapped_target else ["None: every target column appears in the mapping.", ""]
    if mp.extra_outputs:
        L += ["### SELECT columns with no target column", ""] + [f"- {o.name}: `{_c(o.expression)}`" for o in mp.extra_outputs] + [""]
    if mp.unused_source:
        L += ["### Source columns not carried into the target", "", "These columns exist in the source tables but are not mapped "
              "(information only; 'used in filter/join' means the column name appears in a condition).", ""]
        L += _table(["Source table", "Column", "Used in filter/join"], [(_short(t), c, "yes" if u else "no") for t, c, u in mp.unused_source[:200]])
    for w in mp.warnings:
        L.append(f"- **Warning:** {w}")
    if mp.warnings:
        L.append("")

    L += ["## 7. Transformation logic", "", f"_Source: {SRC_SQL}; explanations are {SRC_USER}._", ""]
    derived = [r for r in mp.rows if r.kind not in ("DIRECT",)]
    if derived:
        for r in derived:
            L.append(f"- **{r.target_column}** ({r.kind.lower()}"
                     + (f"; functions: {', '.join(r.functions)}" if r.functions else "") + f"): `{_c(r.transformation)}`")
            for n in r.type_notes:
                L.append(f"  - metadata: {n}")
            if r.explanation or d.explanations.get(r.target_column):
                L.append(f"  - Supplied explanation (NOT verified): {_c(r.explanation or d.explanations.get(r.target_column))}")
        L.append("")
    else:
        L += ["All columns are copied without transformation.", ""]
    if m.column_aliases:
        L += ["Column aliases in the SQL: " + "; ".join(f"`{a}` = `{_c(e)}`" for a, e in m.column_aliases) + "", ""]
    if m.table_aliases:
        L += ["Table aliases: " + ", ".join(f"`{a}` = {_short(t)}" for a, t in m.table_aliases) + "", ""]
    if d.explanations and d.explanation_origin:
        L += [f"Explanations were supplied manually: **{d.explanation_origin}**. They describe intent and have not been verified "
              "against data by this application.", ""]

    L += ["## 8. Join conditions", "", f"_Source: {SRC_SQL}._", ""]
    L += _table(["Join", "Table", "Alias", "Condition"], [(j.kind, _short(j.table), j.alias, j.condition or "(none)") for j in m.joins]) \
        if m.joins else ["No joins: a single source is read.", ""]

    L += ["## 9. Filtering conditions", "", f"_Source: {SRC_SQL}. SQLGlot normalises the text (for example IS NOT NULL appears as NOT ... IS NULL)._", ""]
    L += _table(["Clause", "Condition"], [(f.clause, f.text) for f in m.filters]) if m.filters else ["No filters: all source rows are read.", ""]

    L += ["## 10. Primary keys", "", f"_Source: {SRC_META}. Snowflake records primary keys as information only and does not enforce them._", ""]
    keys = [("Target " + (_short(tgt.qualified.upper()) if tgt else mp.target_name), _pk_text(tgt))] if (tgt or mp.target_name) else []
    keys += [("Source " + _short(s), _pk_text(_lookup(d.structures, s))) for s in srcs]
    if m.merge_keys:
        keys.append(("MERGE match keys in the SQL", ", ".join(m.merge_keys)))
    L += _table(["Object", "Key"], keys) if keys else ["No key information available.", ""]

    L += ["## 11. Dependencies", "", f"_Source: {SRC_SQL}._", ""]
    L += [f"- Reads from: {', '.join(_short(s) for s in srcs) or 'none identified'}",
          f"- Writes to: {mp.target_name or 'not identified'}"]
    if m.ctes:
        L.append(f"- Intermediate CTEs: {', '.join(m.ctes)}")
    for kind, text in d.other_statements:
        L.append(f"- Other statement in the script: {kind}: `{_c(text)[:160]}`")
    udf = sorted({f for r in mp.rows for f in r.functions if f not in _KNOWN_FUNCTIONS})
    if udf:
        L.append(f"- Functions to check (not in this module's list of common built-ins; may be user-defined): {', '.join(udf)}")
    L += ["- Scheduling, orchestration, upstream loads and downstream consumers are not discoverable from SQL or metadata and are not stated.", ""]

    L += ["## 12. Data quality considerations", "", "Generated by rules over the SQL and metadata. They are prompts for review, not findings "
          "from data.", ""]
    if d.quality:
        L += _table(["Level", "Area", "Consideration", "Basis"], [(q.level.upper(), q.area, q.text, q.basis) for q in d.quality])
    else:
        L += ["No considerations were generated.", ""]

    L += ["## 13. Assumptions", ""]
    ass = [f"The supplied SQL is the code that is (or will be) deployed. Metadata was read from Snowflake at {d.metadata_loaded_at or 'an unknown time'} "
           "and may have changed since.",
           "Names are shown in upper case; quoted case-sensitive identifiers are matched case-insensitively.",
           "Every mapping is inferred (see the notice above). Rows marked UNCERTAIN need a person to confirm them."]
    if m.positional:
        ass.append("The INSERT has no column list, so source and target columns are matched by position using the target's current column order.")
    if any("SELECT *" in r for x in mp.rows for r in x.reasons) or any(o.note == "star" for o in m.outputs):
        ass.append("SELECT * was expanded using the metadata read at generation time; later column changes would alter the load.")
    if d.metadata_errors:
        ass.append("Some metadata could not be loaded (section 4), so checks that depend on it were skipped.")
    if d.existing_doc.strip():
        ass.append("The existing documentation supplied by the user has not been verified (see the appendix).")
    L += [f"- {a}" for a in ass] + [""]

    L += ["## 14. Deployment considerations", "", "A generic checklist chosen from the statement type. It is not derived from your environment.", ""]
    dep = []
    stmts = {k for k, _ in d.other_statements}
    has_reset = any(k in ("TRUNCATE", "DELETE") for k in stmts)
    if m.kind == STMT_INSERT:
        dep.append("A plain INSERT is not idempotent: re-running it adds the rows again unless the target is emptied first"
                   + (" (this script contains a TRUNCATE/DELETE step: check what happens if the INSERT fails after it)." if has_reset
                      else " (no TRUNCATE or DELETE was found in the supplied script)."))
    elif m.kind == STMT_MERGE:
        dep.append("MERGE can be re-run safely only if the match keys are unique in the source; duplicate source keys may raise an error or "
                   "give nondeterministic results (see the ERROR_ON_NONDETERMINISTIC_MERGE parameter).")
    elif m.kind in ("CREATE TABLE AS SELECT", "CREATE VIEW"):
        dep.append("CREATE OR REPLACE re-creates the object: check grants, dependants and time-travel expectations before running.")
    dep += ["Confirm the role used has the privileges required on every source and the target (not determinable here).",
            "Confirm warehouse size and expected data volume with the data owners (row counts above are approximate metadata).",
            "Run the validation queries (section 15) on a non-production copy first and keep the results with the change record."]
    L += [f"- {x}" for x in dep] + [""]

    L += ["## 15. Validation queries", "", "Read-only SELECT statements generated by the application from the SQL and metadata. "
          "**They have not been run.** Review each before executing it.", ""]
    for q in d.queries:
        L += [f"### {q.key}. {q.title}", "", q.purpose, "", f"Expectation: {q.expectation}", "", "```sql", q.sql + ";", "```", ""]
    if not d.queries:
        L += ["None could be generated (target or source tables not identified).", ""]

    L += _extra_sections(d, m, mp, tgt, srcs, ass, counts)

    if d.open_questions:
        L += ["## Appendix A. Open questions supplied with the explanations", ""] + [f"- {q}" for q in d.open_questions] + [""]
    if d.existing_doc.strip():
        known = {t for t in srcs} | ({tgt.qualified.upper()} if tgt else ({mp.target_name} if mp.target_name else set()))
        L += ["## Appendix B. Existing documentation (supplied by the user, not verified)", ""]
        miss = _doc_mentions(d.existing_doc, known)
        if miss:
            L += ["Tables named in the existing documentation that do not appear in this SQL: " + ", ".join(miss) +
                  ". Check whether the documentation is out of date.", ""]
        L += ["```text", d.existing_doc.strip()[:20000], "```", ""]
    L += ["---", "Generated by the Snowflake AI Engineering Copilot from the supplied SQL and Snowflake metadata. No AI was called to "
          "produce it. Review before sharing.", ""]
    return "\n".join(L)


# ------------------------------------------------------------------------------------------ extra sections
CONFIRMED_FACT, INFERRED, UNKNOWN, ASSUMPTION = "Confirmed fact", "Inferred", "Unknown", "Assumption requiring validation"


def type_rows(mp) -> list:
    """(target column, source column(s) and types, target type, conversion, note) from metadata and the inferred mapping."""
    out = []
    for r in mp.rows:
        src = "; ".join(r.source_types) or ("(constant or unresolved)" if not r.source_columns else "; ".join(r.source_columns))
        stypes = {t.rsplit(": ", 1)[-1] for t in r.source_types}
        if not r.source_columns:
            conv = "constant / system value"
        elif r.kind in ("DIRECT", "RENAME") and stypes == {r.target_type} and not r.type_notes:
            conv = "none (same type)"
        elif r.kind in ("DIRECT", "RENAME"):
            conv = "implicit conversion or narrowing" if r.type_notes else "none or implicit (types not fully known)"
        elif "CAST" in r.functions or "TRY_CAST" in r.functions or any(f.startswith(("TO_", "TRY_TO_")) for f in r.functions):
            conv = "explicit: " + ", ".join(f for f in r.functions if f in ("CAST", "TRY_CAST") or f.startswith(("TO_", "TRY_TO_")))
        else:
            conv = "result type of the expression, converted implicitly to the target type"
        out.append((r.target_column, src, r.target_type or "n/a", conv, "; ".join(r.type_notes)))
    return out


def _extra_sections(d, m, mp, tgt, srcs, ass, counts) -> list:
    L = []
    L += ["## 16. Data type mappings", "", f"_Types: {SRC_META}. Conversion column: {SRC_BOTH} (inferred)._", ""]
    rows = type_rows(mp)
    L += _table(["Target column", "Source column(s): type", "Target type", "Conversion", "Metadata note"], rows) if rows else ["No mapping rows.", ""]

    L += ["## 17. Business rules", "", "Only rules that are visible in the SQL or stated by you are listed. **Nothing is invented**; each rule needs a business owner to confirm it.", ""]
    rules = []
    if d.business_requirement.strip():
        rules.append((CONFIRMED_FACT + " (user statement)", "Requirement as supplied: " + _c(d.business_requirement)[:300]))
    for f in m.filters:
        rules.append((INFERRED, f"Rows are loaded only when {f.clause}: {f.text}"))
    for r in mp.rows:
        if r.kind == "CASE" or "CASE" in r.functions:
            rules.append((INFERRED, f"{r.target_column} is derived by a conditional rule: {_c(r.transformation)[:200]}"))
        elif "COALESCE" in r.functions or "NVL" in r.functions or "IFNULL" in r.functions:
            rules.append((INFERRED, f"{r.target_column} substitutes a default for NULL: {_c(r.transformation)[:160]}"))
    for j in m.joins:
        rules.append((INFERRED, f"{j.kind} join to {_short(j.table)} on {j.condition or '(no condition)'}: " + (
            "source rows without a match are dropped" if j.kind == "INNER" else "source rows without a match are kept with NULLs" if j.kind in ("LEFT", "FULL") else "")))
    if m.distinct:
        rules.append((INFERRED, "Duplicate output rows are removed (SELECT DISTINCT)."))
    L += _table(["Evidence class", "Rule"], rules) if rules else ["No business rules can be read from the SQL.", ""]
    unknown = [f"{r.target_column}: no rule is stated for values matching no CASE branch (no ELSE)" for r in mp.rows if r.kind == "CASE" and "ELSE" not in r.transformation.upper()]
    unknown += [f"{r.target_column}: NOT NULL target fed by an expression; NULL-input behaviour is not stated" for r in mp.rows if r.target_nullable is False and r.kind not in ("DIRECT", "RENAME")]
    unknown += [f"{r.target_column}: mapping is UNCERTAIN ({'; '.join(r.reasons)[:90]})" for r in mp.uncertain]
    L += ["**Unknown / not stated (needs a business decision):**", ""] + [f"- {u}" for u in unknown] + ([] if unknown else ["- None found by the rules. This does not mean there are none."]) + [""]

    L += ["## 18. Error handling recommendations", "", "Generic recommendations chosen by rules from the SQL and metadata. They are **not** derived from your environment or orchestration tool.", ""]
    rec = []
    if m.kind == STMT_INSERT:
        rec.append("Make the load restartable: empty the target slice first (TRUNCATE/DELETE in the same controlled step) or load by a key, because a plain INSERT adds rows again when re-run.")
    if m.kind == STMT_MERGE:
        rec.append("Ensure the source is unique on the MERGE keys; otherwise the statement can fail or behave nondeterministically.")
    if any(x.type_notes for x in mp.rows) or any(any(f.startswith(("TO_", "CAST")) for f in x.functions) for x in mp.rows):
        rec.append("Decide per converted column whether a bad value should fail the load (CAST) or be rejected and counted (TRY_CAST / TRY_TO_*); do not let it silently become NULL.")
    if any(u.severity == "warning" for u in mp.unmapped_target):
        rec.append("NOT NULL target columns that the SQL does not load will make the INSERT fail; supply them or add a default.")
    if any(j.kind in ("LEFT", "FULL") for j in m.joins):
        rec.append("Count rows with no join match (NULLs in the joined columns) after each load and alert above an agreed threshold.")
    if m.joins:
        rec.append("Check join keys for duplicates before loading; a duplicated key silently multiplies rows.")
    rec += ["Record rows read, rows written and rows rejected for every run, and keep them with the run id.", "Stop and alert on the first failed statement; do not continue downstream steps after a failed load.",
            "Use a role limited to SELECT on the sources and INSERT/MERGE on the target, and log the Snowflake query id of each statement."]
    L += [f"- {x}" for x in rec] + [""]

    L += ["## 19. Testing requirements", "", "Derived from the mapping and checks above. The Test Generator module can turn these into test cases; **nothing here has been run**.", ""]
    treq = ["Row count: compare source and target counts and explain every difference caused by the filters and joins (validation query V1)."]
    if tgt is not None and tgt.primary_key:
        treq.append(f"Key uniqueness: no duplicate {', '.join(tgt.primary_key)} in the target (Snowflake does not enforce it).")
    treq += [f"NOT NULL: {x.target_column} must never be NULL." for x in mp.rows if x.target_nullable is False][:6]
    treq += [f"Transformation: verify {x.target_column} for typical, boundary and NULL inputs against an independent calculation ({_c(x.transformation)[:80]})." for x in mp.rows if x.kind not in ("DIRECT", "RENAME")][:8]
    treq += [f"Type/boundary: {x.target_column}: {n}" for x in mp.rows for n in x.type_notes][:6]
    treq += [f"Join: test a source row without a match in {_short(j.table)} and a duplicated key ({j.kind})." for j in m.joins]
    treq += [f"Uncertain mapping {x.target_column}: confirm with the owner before writing the test." for x in mp.uncertain]
    treq.append("Regression: re-run the load and confirm the target is unchanged; record results for each run.")
    L += [f"- {x}" for x in treq] + [""]

    L += ["## 20. Evidence summary", "", "Every statement in this document belongs to one of four classes.", ""]
    facts = [f"SQL supplied by the user ({len(d.sql):,} characters), analysed as a {m.kind} statement.",
             f"Snowflake metadata was read for {len(d.structures)} table(s) at {d.metadata_loaded_at or 'an unknown time'} (types, nullability, declared keys, approximate row counts)."]
    facts += [f"{_short(st.qualified.upper())} declared primary key: {_pk_text(st)}." for st in d.structures if st.primary_key][:6]
    inferred = [f"{counts['INFERRED - DIRECT']} direct and {counts['INFERRED - DERIVED']} derived mapping(s), inferred from the SQL (not confirmed).",
                f"{len(m.joins)} join(s), {len(m.filters)} filter clause(s) and the business rules in section 17, read from the SQL text."]
    unk = ["Schedule, orchestration, upstream sources and downstream consumers.", "Business meaning of any rule not stated in the requirement.", "Performance expectations (no SLA supplied)."]
    unk += [f"Metadata for {n}: {msg}" for n, cat, msg in d.metadata_errors] + [f"{r.target_column}: UNCERTAIN mapping" for r in mp.uncertain]
    L += _table(["Class", "Statements"], [(CONFIRMED_FACT, " | ".join(facts)), (INFERRED, " | ".join(inferred)), (UNKNOWN, " | ".join(unk)), (ASSUMPTION, " | ".join(ass))])
    L += ["_Confirmed fact means only: supplied by you, or reported by Snowflake at the time stated. It never refers to an inferred mapping._", ""]
    return L


_KNOWN_FUNCTIONS = {
    "CAST", "TRY_CAST", "CASE", "IFF", "IF", "COALESCE", "NVL", "NVL2", "NULLIF", "UPPER", "LOWER", "TRIM", "LTRIM", "RTRIM", "SUBSTR",
    "SUBSTRING", "LEFT", "RIGHT", "REPLACE", "CONCAT", "LENGTH", "LEN", "INITCAP", "SPLIT_PART", "REGEXP_REPLACE", "REGEXP_SUBSTR", "TO_DATE",
    "TO_TIMESTAMP", "TO_TIMESTAMP_NTZ", "TO_VARCHAR", "TO_CHAR", "TO_NUMBER", "TO_DECIMAL", "TO_BOOLEAN", "TRY_TO_DATE", "TRY_TO_NUMBER",
    "TRY_TO_TIMESTAMP", "DATEADD", "DATEDIFF", "DATE_TRUNC", "EXTRACT", "YEAR", "MONTH", "DAY", "CURRENT_TIMESTAMP", "CURRENT_DATE", "SYSDATE",
    "ROUND", "FLOOR", "CEIL", "ABS", "MOD", "SUM", "COUNT", "AVG", "MIN", "MAX", "ROW_NUMBER", "RANK", "DENSE_RANK", "LAG", "LEAD",
    "FIRST_VALUE", "LAST_VALUE", "HASH", "MD5", "SHA2", "ARRAY_AGG", "LISTAGG", "OBJECT_CONSTRUCT", "PARSE_JSON", "GET", "FLATTEN", "DECODE",
    "ZEROIFNULL", "IFNULL", "GREATEST", "LEAST", "BOOLOR", "BOOLAND", "TIMESTAMPDIFF", "TIMESTAMPADD", "LAST_DAY", "DAYNAME", "TRUNC",
    "TO_TIME", "ARRAY_SIZE", "TRY_PARSE_JSON", "STARTSWITH", "ENDSWITH", "CONTAINS", "POSITION", "CHARINDEX", "REPEAT", "LPAD", "RPAD", "ASCII",
}


# ------------------------------------------------------------------------------------------------ excel
_ILLEGAL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _xl(v):
    if v is None:
        return ""
    if isinstance(v, bool):
        return "Y" if v else "N"
    if isinstance(v, (int, float)):
        return v
    return _ILLEGAL.sub("", str(v))[:32000]


def _put(ws, row: int, values, bold=False, fill=None, wrap=True):
    from openpyxl.styles import Alignment, Font, PatternFill
    for col, v in enumerate(values, 1):
        cell = ws.cell(row=row, column=col, value=_xl(v))
        if isinstance(cell.value, str):
            cell.data_type = "s"            # never let text such as "=1+1" become a formula
        cell.alignment = Alignment(wrap_text=wrap, vertical="top")
        if bold:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="1F4E79")
        elif fill:
            cell.fill = PatternFill("solid", fgColor=fill)


def _sheet(wb, title: str, headers, rows, widths=None, fills=None, first=False):
    ws = wb.active if first else wb.create_sheet()
    ws.title = title[:31]
    _put(ws, 1, headers, bold=True)
    for i, r in enumerate(rows, 2):
        _put(ws, i, r, fill=(fills[i - 2] if fills else None))
    ws.freeze_panes = "A2"
    if rows:
        ws.auto_filter.ref = ws.dimensions
    for i, w in enumerate(widths or [], 1):
        ws.column_dimensions[ws.cell(row=1, column=i).column_letter].width = w
    return ws


_FILL = {CERT_UNCERTAIN: "FFE699", "UNMAPPED": "F8CBAD", CERT_DERIVED: "DDEBF7", CERT_DIRECT: None}


def build_workbook(d: EtlDocData) -> bytes:
    from openpyxl import Workbook
    mp, m = d.mapping, d.model
    wb = Workbook()
    counts = mp.counts()
    ws = wb.active
    ws.title = "README"
    info = [("Source-to-target mapping", ""), ("Generated (UTC)", d.generated_at), ("Target", mp.target_name),
            ("Statement", m.kind), ("Mapping basis", mp.basis), ("Metadata read at", d.metadata_loaded_at or "not read"),
            ("INFERRED - DIRECT", counts[CERT_DIRECT]), ("INFERRED - DERIVED", counts[CERT_DERIVED]),
            ("UNCERTAIN", counts[CERT_UNCERTAIN]), ("Target columns not loaded", counts["UNMAPPED"]), ("", ""),
            ("IMPORTANT", INFERENCE_NOTICE),
            ("INFERRED - DIRECT", "The SQL copies one source column to the target column."),
            ("INFERRED - DERIVED", "The SQL computes the target value from source columns or constants."),
            ("UNCERTAIN", "The parser could not be sure; a person must confirm (see 'Uncertainty reasons')."),
            ("Reviewer decision", "Empty / 'Not reviewed' unless a person recorded a decision. The application never sets 'Confirmed'."),
            ("Manual explanation", "Text supplied by a person or pasted from a Claude reply; not verified by this application.")]
    for i, (a, b) in enumerate(info, 1):
        _put(ws, i, (a, b), bold=(i == 1))
    ws.column_dimensions["A"].width = 28
    ws.column_dimensions["B"].width = 110

    rows, fills = [], []
    for i, r in enumerate(mp.rows, 1):
        rows.append((i, mp.target_name, r.target_column, r.target_type, {True: "Y", False: "N", None: ""}[r.target_nullable],
                     "Y" if r.target_pk else "", "; ".join(dict.fromkeys(_short(t) for t in r.source_tables)),
                     "; ".join(s.rsplit(".", 1)[1] for s in r.source_columns), "; ".join(r.source_types), r.transformation, r.kind,
                     r.certainty, "; ".join(r.reasons), "; ".join(r.type_notes), "Y" if r.complex else "", r.review,
                     r.explanation or d.explanations.get(r.target_column, "")))
        fills.append(_FILL.get(r.certainty))
    _sheet(wb, "Mapping", ["#", "Target table", "Target column", "Target type", "Nullable", "PK", "Source table(s)", "Source column(s)",
                           "Source type(s)", "Transformation (SQL)", "Kind", "Certainty", "Uncertainty reasons", "Metadata notes",
                           "Complex", "Reviewer decision", "Manual explanation (not verified)"], rows,
           [5, 30, 24, 16, 9, 5, 30, 28, 34, 60, 12, 20, 50, 50, 9, 20, 50], fills)
    _sheet(wb, "Uncertain", ["Target column", "Why it is uncertain", "Transformation (SQL)"],
           [(r.target_column, "; ".join(r.reasons), r.transformation) for r in mp.uncertain], [26, 80, 70])
    _sheet(wb, "Unmapped target", ["Target column", "Type", "Nullable", "Default", "Identity", "Severity", "Note"],
           [(u.column, u.data_type, u.nullable, u.default, u.identity, u.severity, u.message) for u in mp.unmapped_target],
           [26, 18, 9, 20, 9, 10, 80], [("F8CBAD" if u.severity == "warning" else None) for u in mp.unmapped_target])
    _sheet(wb, "Source not mapped", ["Source table", "Column", "Appears in filter/join"],
           [(t, c, "yes" if u else "no") for t, c, u in mp.unused_source], [50, 28, 20])
    _sheet(wb, "Data type mappings", ["Target column", "Source column(s): type", "Target type", "Conversion", "Metadata note"], type_rows(mp), [26, 70, 18, 50, 60])
    _sheet(wb, "Joins", ["Join", "Table", "Alias", "Condition"], [(j.kind, j.table, j.alias, j.condition) for j in m.joins], [10, 50, 12, 70])
    _sheet(wb, "Filters", ["Clause", "Condition"], [(f.clause, f.text) for f in m.filters], [18, 110])
    _sheet(wb, "Data quality", ["Level", "Area", "Consideration", "Basis"], [(q.level, q.area, q.text, q.basis) for q in d.quality],
           [10, 22, 110, 22])
    _sheet(wb, "Validation queries", ["Key", "Title", "Purpose", "Expectation", "SQL (not executed)"],
           [(q.key, q.title, q.purpose, q.expectation, q.sql) for q in d.queries], [7, 36, 50, 60, 90])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# ------------------------------------------------------------------------------------------------ sql reference
def build_sql_reference(d: EtlDocData) -> str:
    mp = d.mapping
    f = format_sql(d.sql)
    L = ["-- ============================================================================",
         f"-- ETL SQL REFERENCE: {mp.target_name or 'target not identified'}",
         f"-- Generated (UTC): {d.generated_at}",
         "-- Nothing in this file was executed by the application. Review every statement before running it.",
         "-- Column mappings in the accompanying documents are INFERRED from this SQL and Snowflake metadata; they are not confirmed mappings.",
         "-- ============================================================================", "",
         "-- ----- 1. TRANSFORMATION SQL (exactly as supplied by the user) -----", "", d.sql.strip(), ""]
    if f.ok:
        L += ["", f"-- ----- 2. FORMATTED COPY ({f.note}) -----", ""] + f.text.strip().splitlines() + [""]
    L += ["", "-- ----- 3. VALIDATION QUERIES (read-only SELECT statements generated by the application; NOT executed) -----", ""]
    for q in d.queries:
        L += [f"-- {q.key}. {q.title}", f"--   Purpose: {q.purpose}", f"--   Expectation: {q.expectation}", q.sql + ";", ""]
    if not d.queries:
        L += ["-- None could be generated.", ""]
    return "\n".join(L).replace("\r\n", "\n")
