"""Source-to-target mapping built from the SQL lineage plus real Snowflake metadata.

CERTAINTY VOCABULARY (the application never uses the word "confirmed" for its own results):
  INFERRED - DIRECT   the SQL copies one source column to the target column (name resolved without ambiguity)
  INFERRED - DERIVED  the SQL computes the target column from one or more source columns or constants
  UNCERTAIN           the parser could not be sure (ambiguous or unresolved column, positional match with a different
                      name, SELECT * without metadata, subquery, matched by name only, column missing in metadata, ...)
  UNMAPPED            a target column that the SQL does not load
A person may later record a decision per row (REVIEW_*). That decision is theirs, not the application's.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from copilot.services.etl_lineage import (
    KIND_CONST, KIND_STAR, PASS_THROUGH, STMT_INSERT, STMT_MERGE, STMT_SELECT, STMT_VIEW, EtlModel, OutputColumn,
)

CERT_DIRECT, CERT_DERIVED, CERT_UNCERTAIN, CERT_UNMAPPED = "INFERRED - DIRECT", "INFERRED - DERIVED", "UNCERTAIN", "UNMAPPED"
REVIEW_NONE, REVIEW_CONFIRMED, REVIEW_REJECTED = "Not reviewed", "Confirmed by reviewer", "Rejected by reviewer"
REVIEW_CHOICES = (REVIEW_NONE, REVIEW_CONFIRMED, REVIEW_REJECTED)
_RANK = {CERT_DIRECT: 0, CERT_DERIVED: 1, CERT_UNCERTAIN: 2}

_FAMILY = {"TEXT": "TEXT", "VARCHAR": "TEXT", "CHAR": "TEXT", "STRING": "TEXT",
           "NUMBER": "NUMERIC", "FIXED": "NUMERIC", "FLOAT": "NUMERIC", "REAL": "NUMERIC", "DOUBLE": "NUMERIC",
           "DATE": "DATE", "TIME": "TIME", "BOOLEAN": "BOOLEAN", "BINARY": "BINARY",
           "VARIANT": "SEMI", "OBJECT": "SEMI", "ARRAY": "SEMI"}


def _family(data_type: str) -> str:
    t = (data_type or "").upper()
    return "TIMESTAMP" if t.startswith("TIMESTAMP") else _FAMILY.get(t, t)


@dataclass
class MappingRow:
    position: int
    target_column: str
    target_type: str = ""
    target_nullable: bool | None = None
    target_pk: bool = False
    source_columns: tuple = ()          # "DB.SCHEMA.TABLE.COLUMN"
    source_types: tuple = ()
    transformation: str = ""
    kind: str = ""
    certainty: str = CERT_UNCERTAIN
    reasons: tuple = ()                 # why UNCERTAIN
    type_notes: tuple = ()              # facts from metadata (narrowing, nullability, implicit conversion)
    functions: tuple = ()
    complex: bool = False
    origin: str = "select"
    review: str = REVIEW_NONE
    explanation: str = ""               # MANUALLY SUPPLIED by a person (never generated here)

    @property
    def uncertain(self) -> bool:
        return self.certainty == CERT_UNCERTAIN

    @property
    def source_tables(self) -> tuple:
        return tuple(dict.fromkeys(c.rsplit(".", 1)[0] for c in self.source_columns))


@dataclass(frozen=True)
class UnmappedColumn:
    column: str
    data_type: str
    nullable: bool
    default: str
    identity: bool
    severity: str                       # info | warning
    message: str


@dataclass
class MappingReport:
    rows: list = field(default_factory=list)
    unmapped_target: list = field(default_factory=list)
    unused_source: list = field(default_factory=list)       # (table, column, used_in_filter_or_join)
    extra_outputs: list = field(default_factory=list)       # outputs with no target column
    warnings: list = field(default_factory=list)
    basis: str = ""
    target_name: str = ""
    target_known: bool = False

    @property
    def uncertain(self) -> list:
        return [r for r in self.rows if r.uncertain]

    @property
    def complex_rows(self) -> list:
        return [r for r in self.rows if r.complex or r.uncertain]

    def counts(self) -> dict:
        c = {CERT_DIRECT: 0, CERT_DERIVED: 0, CERT_UNCERTAIN: 0}
        for r in self.rows:
            c[r.certainty] = c.get(r.certainty, 0) + 1
        c[CERT_UNMAPPED] = len(self.unmapped_target)
        return c


def _lookup(structures, qualified: str):
    parts = qualified.upper().split(".")
    hits = [s for s in structures if [s.database.upper(), s.schema.upper(), s.name.upper()][-len(parts):] == parts]
    return hits[0] if len(hits) == 1 else None


def _certainty(o_list: list, extra: list) -> tuple:
    reasons = [r for o in o_list for r in o.reasons if not r.startswith("expanded from SELECT *")] + extra
    if reasons or any(o.kind == KIND_STAR for o in o_list):
        return CERT_UNCERTAIN, tuple(dict.fromkeys(reasons))
    if all(o.kind in PASS_THROUGH and len(o.sources) == 1 for o in o_list):
        return CERT_DIRECT, ()
    if all(o.sources or o.kind == KIND_CONST for o in o_list):
        return CERT_DERIVED, ()
    return CERT_UNCERTAIN, ("no source column could be identified",)


def _type_notes(structures, sources, target_col) -> tuple:
    notes = []
    for s in sources:
        st = _lookup(structures, s.table)
        sc = st.column(s.column) if st else None
        if sc is None or target_col is None:
            continue
        sf, tf = _family(sc.data_type), _family(target_col.data_type)
        if sf != tf:
            notes.append(f"type changes from {sc.display_type} to {target_col.display_type} (implicit conversion by Snowflake)")
        elif sf == "TEXT" and sc.char_max_length and target_col.char_max_length and target_col.char_max_length < sc.char_max_length:
            notes.append(f"target {target_col.display_type} is shorter than source {sc.display_type}: long values would fail or be cut")
        elif sf == "NUMERIC" and sc.numeric_precision and target_col.numeric_precision:
            if (target_col.numeric_scale or 0) < (sc.numeric_scale or 0):
                notes.append(f"target scale {target_col.numeric_scale} is smaller than source scale {sc.numeric_scale}: values would be rounded")
            elif (target_col.numeric_precision - (target_col.numeric_scale or 0)) < (sc.numeric_precision - (sc.numeric_scale or 0)):
                notes.append(f"target {target_col.display_type} holds fewer integer digits than source {sc.display_type}: overflow possible")
        if sc.nullable and not target_col.nullable and not target_col.is_identity:
            notes.append("source column is nullable but the target column is NOT NULL: NULL values would be rejected")
    return tuple(dict.fromkeys(notes))


def build_mapping(model: EtlModel, structures, target_structure=None, user_target: str = "") -> MappingReport:
    """Build the mapping rows. ``structures`` are every loaded TableStructure (sources and target)."""
    rep = MappingReport()
    if not model.is_load:
        rep.warnings.append(model.error or "The statement does not load data.")
        return rep
    tgt_name = model.target or user_target
    rep.target_name = tgt_name.upper()
    tgt = target_structure or (_lookup(structures, tgt_name) if tgt_name else None)
    rep.target_known = tgt is not None
    pairs = []                              # (target column name, [outputs], extra reasons)
    outs = list(model.outputs)

    if model.kind == STMT_MERGE:
        rep.basis = "MERGE: target columns come from the UPDATE SET and INSERT column lists"
        by = {}
        for o in outs:
            by.setdefault(o.name, []).append(o)
        pairs = [(n, v, []) for n, v in by.items()]
    elif model.target_columns:
        names = list(model.target_columns)
        rep.basis = "explicit column list in the statement (matched to the SELECT by position)"
        if len(names) != len(outs):
            rep.warnings.append(f"The column list has {len(names)} name(s) but the SELECT returns {len(outs)} column(s); "
                                "Snowflake would reject this statement.")
        pairs = [(n, [o], []) for n, o in zip(names, outs)]
        rep.extra_outputs = outs[len(names):]
    elif model.kind == STMT_INSERT:
        if tgt is not None:
            names = [c.name.upper() for c in tgt.columns]
            rep.basis = "positional: INSERT has no column list, so SELECT column N loads target column N (target column order read from metadata)"
            if len(names) != len(outs):
                rep.warnings.append(f"The target has {len(names)} column(s) but the SELECT returns {len(outs)}; "
                                    "the load would fail or leave columns unloaded.")
            pairs = []
            for n, o in zip(names, outs):
                extra = []
                if o.kind in PASS_THROUGH and o.sources and o.sources[0].column != n:
                    extra.append(f"matched by position only: source column {o.sources[0].column} loads target column {n}")
                pairs.append((n, [o], extra))
            rep.extra_outputs = outs[len(names):]
        else:
            rep.basis = "positional, but the target metadata is not available; target names are taken from the SELECT"
            pairs = [(o.name, [o], ["target metadata unavailable; positional match could not be checked"]) for o in outs]
    elif model.kind == STMT_VIEW or model.kind != STMT_SELECT:
        rep.basis = "the new object takes its column names from the SELECT"
        pairs = [(o.name, [o], []) for o in outs]
    else:                                    # plain SELECT: match by name against the stated target
        if tgt is not None:
            rep.basis = "no INSERT in the SQL: output columns were matched to target columns BY NAME ONLY"
            tnames = {c.name.upper() for c in tgt.columns}
            for o in outs:
                if o.name in tnames:
                    pairs.append((o.name, [o], ["matched to the target by column name only; the SQL has no INSERT or column list"]))
                else:
                    rep.extra_outputs.append(o)
        else:
            rep.basis = "no target given and the SQL has no INSERT: target names are the SELECT output names"
            pairs = [(o.name, [o], ["no target table was identified"]) for o in outs]

    mapped = set()
    for pos, (name, olist, extra) in enumerate(pairs, 1):
        name = name.upper()
        tcol = tgt.column(name) if tgt else None
        if tgt is not None and tcol is None:
            extra = extra + [f"target column {name} was not found in the metadata of {tgt.qualified.upper()}"]
        cert, reasons = _certainty(olist, extra)
        sources = tuple(dict.fromkeys(s for o in olist for s in o.sources))
        if len(olist) > 1:
            text = " ; ".join(f"{o.origin.replace('merge_', '').upper()}: {o.expression}" for o in olist)
            kind = olist[0].kind if len({o.kind for o in olist}) == 1 else "MULTIPLE"
        else:
            text, kind = olist[0].expression, olist[0].kind
        src_types = tuple(f"{c.table}.{c.column}: {sc.display_type}" for c in sources
                          if (st := _lookup(structures, c.table)) and (sc := st.column(c.column)))
        mapped.add(name)
        rep.rows.append(MappingRow(
            pos, name, tcol.display_type if tcol else "", tcol.nullable if tcol else None,
            bool(tgt and name in {p.upper() for p in tgt.primary_key}),
            tuple(s.text for s in sources), src_types, text, kind, cert, reasons,
            _type_notes(structures, sources, tcol) if all(o.kind in PASS_THROUGH for o in olist) else (),
            tuple(dict.fromkeys(f for o in olist for f in o.functions)), any(o.complex for o in olist),
            olist[0].origin))

    if tgt is not None and (model.kind != STMT_MERGE or True):
        for c in tgt.columns:
            if c.name.upper() in mapped:
                continue
            if c.is_identity:
                sev, msg = "info", "identity/auto-increment column: filled by Snowflake"
            elif c.default:
                sev, msg = "info", f"not loaded; the column default applies ({c.default})"
            elif c.nullable:
                sev, msg = "info", "not loaded; the column will be NULL"
            else:
                sev, msg = "warning", "not loaded, NOT NULL and no default: an INSERT would fail unless the SQL supplies it"
            if model.kind == STMT_MERGE:
                msg += " (a MERGE may legitimately leave a column untouched on UPDATE; check the INSERT branch)"
            rep.unmapped_target.append(UnmappedColumn(c.name.upper(), c.display_type, bool(c.nullable), c.default or "",
                                                      bool(c.is_identity), sev, msg))

    # source columns never mapped into the target
    used = {(s.table, s.column) for r in rep.rows for s in _srcs(r)}
    cond_text = " ".join([j.condition for j in model.joins] + [f.text for f in model.filters]).upper()
    for t in dict.fromkeys(model.source_tables):
        st = _lookup(structures, t)
        if st is None:
            continue
        for c in st.columns:
            if (t, c.name.upper()) not in used:
                rep.unused_source.append((t, c.name.upper(), bool(re.search(rf"\b{re.escape(c.name.upper())}\b", cond_text))))
    return rep


def _srcs(row: MappingRow):
    from copilot.services.etl_lineage import SourceCol
    for s in row.source_columns:
        t, c = s.rsplit(".", 1)
        yield SourceCol(t, c)
