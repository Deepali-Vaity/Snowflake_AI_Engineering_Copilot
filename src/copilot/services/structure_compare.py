"""Compare a source and a target table structure (pure logic; no Snowflake access).

Matching is by column name (case-insensitive). Name suggestions for unmatched columns are only hints
based on string similarity and are always labelled unverified. Type rules are conservative and describe
what Snowflake's implicit conversion would do; they are not a guarantee about the data.
"""
from __future__ import annotations

import difflib
import re
from dataclasses import dataclass, field

# Compatibility levels, best to worst.
MATCH, COMPATIBLE, NEEDS_CAST, LOSSY, INCOMPATIBLE = "match", "compatible", "needs_cast", "lossy", "incompatible"
LEVEL_ORDER = {MATCH: 0, COMPATIBLE: 1, NEEDS_CAST: 2, LOSSY: 3, INCOMPATIBLE: 4}

ST_MISSING_TARGET = "only_in_source"
ST_MISSING_SOURCE = "only_in_target"
ST_SUGGESTED = "name_suggestion"

_NUMERIC = {"NUMBER", "DECIMAL", "NUMERIC", "INT", "INTEGER", "BIGINT", "SMALLINT", "TINYINT", "BYTEINT"}
_FLOAT = {"FLOAT", "FLOAT4", "FLOAT8", "DOUBLE", "DOUBLE PRECISION", "REAL"}
_TEXT = {"VARCHAR", "TEXT", "STRING", "CHAR", "CHARACTER", "NVARCHAR", "NCHAR"}
_TS = {"TIMESTAMP_NTZ", "TIMESTAMP_LTZ", "TIMESTAMP_TZ", "TIMESTAMP", "DATETIME"}
_SEMI = {"VARIANT", "OBJECT", "ARRAY"}
_TYPE_RE = re.compile(r"^\s*([A-Za-z_ ]+?)\s*(?:\(\s*(\d+)\s*(?:,\s*(\d+))?\s*\))?\s*$")


@dataclass(frozen=True)
class ParsedType:
    raw: str
    family: str          # NUMBER, FLOAT, TEXT, BOOLEAN, DATE, TIME, TS_NTZ, TS_LTZ, TS_TZ, SEMI, BINARY, OTHER
    p1: int | None = None   # NUMBER precision | TEXT length
    p2: int | None = None   # NUMBER scale


def parse_type(display: str) -> ParsedType:
    m = _TYPE_RE.match(display or "")
    if not m:
        return ParsedType(display or "", "OTHER")
    name = m.group(1).upper().strip()
    p1 = int(m.group(2)) if m.group(2) else None
    p2 = int(m.group(3)) if m.group(3) else None
    if name in _NUMERIC:
        return ParsedType(display, "NUMBER", p1 if p1 is not None else 38, p2 if p2 is not None else 0)
    if name in _FLOAT:
        return ParsedType(display, "FLOAT")
    if name in _TEXT:
        return ParsedType(display, "TEXT", p1 if p1 is not None else 16_777_216)
    if name == "BOOLEAN":
        return ParsedType(display, "BOOLEAN")
    if name == "DATE":
        return ParsedType(display, "DATE")
    if name == "TIME":
        return ParsedType(display, "TIME")
    if name in _TS:
        return ParsedType(display, {"TIMESTAMP_LTZ": "TS_LTZ", "TIMESTAMP_TZ": "TS_TZ"}.get(name, "TS_NTZ"))
    if name in _SEMI:
        return ParsedType(display, "SEMI")
    if name in ("BINARY", "VARBINARY"):
        return ParsedType(display, "BINARY")
    return ParsedType(display, "OTHER")


def type_compat(source: str, target: str):
    """(level, explanation) for loading a ``source`` typed value into a ``target`` typed column."""
    s, t = parse_type(source), parse_type(target)
    if s.family == "OTHER" or t.family == "OTHER":
        return NEEDS_CAST, f"unrecognised type ({source} -> {target}); verify manually"
    if s.family == t.family:
        if s.family == "NUMBER":
            s_int, t_int = s.p1 - s.p2, t.p1 - t.p2
            if source.upper() == target.upper() or (s_int <= t_int and s.p2 <= t.p2):
                return (MATCH if (s.p1, s.p2) == (t.p1, t.p2) else COMPATIBLE), \
                    ("same type" if (s.p1, s.p2) == (t.p1, t.p2) else "target is at least as wide")
            return LOSSY, f"target NUMBER({t.p1},{t.p2}) may overflow or round values of {source}"
        if s.family == "TEXT":
            if s.p1 <= t.p1:
                return (MATCH if s.p1 == t.p1 else COMPATIBLE), "target length is sufficient"
            return LOSSY, f"target length {t.p1} is shorter than source length {s.p1}; long values would fail"
        return MATCH, "same type"
    pair = (s.family, t.family)
    if pair == ("NUMBER", "FLOAT"):
        return COMPATIBLE, "converts to floating point (exactness is lost for large values)"
    if pair == ("FLOAT", "NUMBER"):
        return LOSSY, "floating point to fixed-point: rounding"
    if pair == ("DATE", "TS_NTZ"):
        return COMPATIBLE, "date becomes midnight timestamp"
    if pair == ("TS_NTZ", "DATE"):
        return LOSSY, "time of day is discarded"
    if s.family in ("TS_NTZ", "TS_LTZ", "TS_TZ") and t.family in ("TS_NTZ", "TS_LTZ", "TS_TZ"):
        return NEEDS_CAST, "timestamp flavours differ; time-zone semantics change (check session TIMEZONE)"
    if t.family == "TEXT":
        return COMPATIBLE, f"{s.family.lower()} is converted to text implicitly"
    if t.family == "SEMI":
        return COMPATIBLE, "stored as semi-structured value (use PARSE_JSON/TO_VARIANT explicitly)"
    if s.family == "TEXT" and t.family in ("NUMBER", "FLOAT", "DATE", "TIME", "TS_NTZ", "TS_LTZ", "TS_TZ", "BOOLEAN"):
        return NEEDS_CAST, f"text to {t.family.lower()}: use TRY_CAST; unparsable values fail or become NULL"
    if s.family == "SEMI":
        return NEEDS_CAST, "semi-structured to typed column needs an explicit cast (e.g. col::NUMBER)"
    if (s.family, t.family) in (("BOOLEAN", "NUMBER"), ("NUMBER", "BOOLEAN")):
        return NEEDS_CAST, "boolean/number conversion should be explicit"
    return INCOMPATIBLE, f"no sensible implicit conversion from {s.family} to {t.family}"


@dataclass(frozen=True)
class ColumnComparison:
    source_column: str
    target_column: str
    status: str                  # match|compatible|needs_cast|lossy|incompatible|only_in_source|only_in_target|name_suggestion
    source_type: str = ""
    target_type: str = ""
    detail: str = ""
    nullability: str = ""        # note when source nullable and target NOT NULL


@dataclass(frozen=True)
class StructureComparison:
    source: str
    target: str
    rows: tuple
    counts: dict = field(default_factory=dict)
    notes: tuple = ()

    @property
    def issues(self) -> list:
        return [r for r in self.rows if r.status in (NEEDS_CAST, LOSSY, INCOMPATIBLE) or r.nullability]

    def lines(self, limit: int = 40) -> list:
        """Concise, factual lines for inclusion in a prompt."""
        out = [f"Matched by name: {self.counts.get('matched', 0)} column(s); "
               f"only in source: {self.counts.get('only_in_source', 0)}; "
               f"only in target: {self.counts.get('only_in_target', 0)}."]
        for r in self.rows:
            if len(out) >= limit:
                out.append("... (further differences omitted)")
                break
            if r.status in (NEEDS_CAST, LOSSY, INCOMPATIBLE):
                out.append(f"- {r.source_column} ({r.source_type}) -> {r.target_column} ({r.target_type}): "
                           f"{r.status.upper()} - {r.detail}")
            elif r.status == ST_MISSING_TARGET:
                out.append(f"- {r.source_column} exists only in the source ({r.source_type}).")
            elif r.status == ST_MISSING_SOURCE:
                out.append(f"- {r.target_column} exists only in the target ({r.target_type}).")
            elif r.status == ST_SUGGESTED:
                out.append(f"- {r.detail}")
            if r.nullability:
                out.append(f"- {r.target_column}: {r.nullability}")
        return out


def plausible_rename(a: str, b: str) -> bool:
    """Is ``b`` a believable alternative spelling of ``a``? After removing the shared prefix and suffix, the
    leftovers must be empty on at least one side (typo, abbreviation, missing word) or the names must be
    near-identical. Rejects look-alikes such as ALERT_CODE / ALERT_DATE that merely share a prefix."""
    a, b = a.upper(), b.upper()
    i = 0
    while i < min(len(a), len(b)) and a[i] == b[i]:
        i += 1
    j = 0
    while j < min(len(a), len(b)) - i and a[len(a) - 1 - j] == b[len(b) - 1 - j]:
        j += 1
    ra, rb = a[i:len(a) - j], b[i:len(b) - j]
    return (not ra or not rb or difflib.SequenceMatcher(None, a, b).ratio() >= 0.9)


def compare_structures(source, target) -> StructureComparison:
    """``source``/``target`` are TableStructure objects (only .columns/.qualified are used)."""
    s_cols = {c.name.upper(): c for c in source.columns}
    t_cols = {c.name.upper(): c for c in target.columns}
    rows = []
    for name in (n for n in s_cols if n in t_cols):
        s, t = s_cols[name], t_cols[name]
        level, why = type_compat(s.display_type, t.display_type)
        note = ("source column is nullable but the target is NOT NULL: NULLs would be rejected"
                if s.nullable and not t.nullable else "")
        rows.append(ColumnComparison(s.name, t.name, level, s.display_type, t.display_type, why, note))

    only_s = [n for n in s_cols if n not in t_cols]
    only_t = [n for n in t_cols if n not in s_cols]
    suggested_t = set()
    for n in only_s:
        close = [m for m in difflib.get_close_matches(n, [x for x in only_t if x not in suggested_t], n=3, cutoff=0.72)
                 if plausible_rename(n, m)][:1]
        if close:
            suggested_t.add(close[0])
            rows.append(ColumnComparison(
                s_cols[n].name, t_cols[close[0]].name, ST_SUGGESTED, s_cols[n].display_type,
                t_cols[close[0]].display_type,
                f"{s_cols[n].name} might correspond to {t_cols[close[0]].name} (name similarity only; unverified)"))
        else:
            rows.append(ColumnComparison(s_cols[n].name, "", ST_MISSING_TARGET, s_cols[n].display_type))
    for n in only_t:
        if n in suggested_t:
            continue
        t = t_cols[n]
        note = ("target column is NOT NULL and has no default; it needs a value from somewhere"
                if (not t.nullable and not t.default and not t.is_identity) else "")
        if t.is_identity:
            note = ""   # identity/AUTOINCREMENT: Snowflake generates the value
        rows.append(ColumnComparison("", t.name, ST_MISSING_SOURCE, "", t.display_type, nullability=note))

    counts = {"matched": sum(1 for r in rows if r.status in (MATCH, COMPATIBLE, NEEDS_CAST, LOSSY, INCOMPATIBLE)),
              MATCH: 0, COMPATIBLE: 0, NEEDS_CAST: 0, LOSSY: 0, INCOMPATIBLE: 0,
              "only_in_source": sum(1 for r in rows if r.status == ST_MISSING_TARGET),
              "only_in_target": sum(1 for r in rows if r.status == ST_MISSING_SOURCE),
              "suggestions": sum(1 for r in rows if r.status == ST_SUGGESTED)}
    for r in rows:
        if r.status in LEVEL_ORDER:
            counts[r.status] += 1
    order = {MATCH: 3, COMPATIBLE: 3, NEEDS_CAST: 1, LOSSY: 0, INCOMPATIBLE: 0, ST_SUGGESTED: 2,
             ST_MISSING_TARGET: 2, ST_MISSING_SOURCE: 2}
    rows.sort(key=lambda r: (order.get(r.status, 3), (r.source_column or r.target_column).upper()))
    return StructureComparison(source.qualified, target.qualified, tuple(rows), counts)
