"""Snowflake metadata extraction for the Explorer, built on read-only INFORMATION_SCHEMA queries.

Everything returned comes from Snowflake. Nothing is invented: when a query fails or returns
nothing, the result says so (``errors`` / ``notes``) and the corresponding list stays empty.
Row counts and lineage always carry their *evidence* (where the information came from).
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError

from copilot.services.snowflake_service import (
    CAT_NOT_FOUND, CAT_PERMISSION, SnowflakeService, SnowflakeServiceError,
)
from copilot.services.sql_script_service import SAMPLE_MARKER
from copilot.utils.helpers import utc_now_iso
from copilot.utils.validators import quote_identifier

EVIDENCE_VIEW = "view_definition"        # parsed from the view's SQL held by Snowflake
EVIDENCE_DECLARED = "declared_mapping"   # read from GOVERNANCE.SOURCE_TO_TARGET_MAP (authored)
EVIDENCE_NAME = "name_match"             # inferred from identical *_ID column names (weak)


@dataclass(frozen=True)
class TableInfo:
    schema: str
    name: str
    table_type: str
    row_count: int | None        # INFORMATION_SCHEMA metadata value; None for views / unavailable
    bytes: int | None
    created: str
    last_altered: str
    comment: str


@dataclass(frozen=True)
class ColumnInfo:
    schema: str
    table: str
    name: str
    position: int
    data_type: str
    nullable: bool
    char_max_length: int | None
    numeric_precision: int | None
    numeric_scale: int | None
    default: str
    comment: str
    is_identity: bool = False       # AUTOINCREMENT/IDENTITY column: Snowflake fills it, so NOT NULL is fine

    @property
    def display_type(self) -> str:
        return format_data_type(self.data_type, self.char_max_length,
                                self.numeric_precision, self.numeric_scale)


@dataclass(frozen=True)
class LineageEdge:
    source_table: str            # SCHEMA.TABLE (database implied)
    source_column: str
    target_table: str
    target_column: str
    evidence: str
    confidence: str              # high | declared | low
    detail: str = ""


@dataclass
class Snapshot:
    database: str
    retrieved_at: str
    context: dict = field(default_factory=dict)
    databases: list = field(default_factory=list)
    schemas: list = field(default_factory=list)
    tables: list = field(default_factory=list)
    columns: list = field(default_factory=list)
    lineage: list = field(default_factory=list)
    defects: list = field(default_factory=list)      # rows of GOVERNANCE.DQ_DEFECT_LOG (dicts)
    errors: list = field(default_factory=list)       # (section, category, exact message)
    notes: list = field(default_factory=list)
    sample_detected: bool = False
    queries_run: int = 0
    duration_ms: float = 0.0

    def tables_in(self, schema: str) -> list:
        return [t for t in self.tables if t.schema == schema]

    def columns_of(self, schema: str, table: str) -> list:
        return [c for c in self.columns if c.schema == schema and c.table == table]


@dataclass(frozen=True)
class RowCount:
    schema: str
    table: str
    value: int | None
    error_category: str = "none"
    error_message: str = ""


@dataclass(frozen=True)
class TableStructure:
    """Real structure of one table or view, as reported by Snowflake's INFORMATION_SCHEMA."""
    database: str
    schema: str
    name: str
    table_type: str
    row_count: int | None
    columns: tuple                  # ColumnInfo
    primary_key: tuple = ()         # declared (informational, NOT enforced) primary key columns
    notes: tuple = ()
    retrieved_at: str = ""

    @property
    def qualified(self) -> str:
        return f"{self.database}.{self.schema}.{self.name}"

    def column(self, name: str):
        up = (name or "").upper()
        return next((c for c in self.columns if c.name.upper() == up), None)

    def has_column(self, name: str) -> bool:
        return self.column(name) is not None


@dataclass(frozen=True)
class StructureResult:
    ref: tuple                      # (database, schema, table) as requested
    structure: TableStructure | None = None
    error_category: str = "none"
    error_message: str = ""


@dataclass(frozen=True)
class DuplicateKeyProbe:
    table: str
    columns: tuple
    total_rows: int
    distinct_keys: int
    keys_with_duplicates: int
    extra_rows: int                 # rows beyond the first for each duplicated key
    samples: tuple                  # (key values..., count) for a few duplicated keys
    null_key_rows: int

    @property
    def is_unique(self) -> bool:
        return self.keys_with_duplicates == 0


def format_data_type(data_type: str, char_len, precision, scale) -> str:
    dt = (data_type or "").upper()
    if dt in ("TEXT", "VARCHAR") and char_len:
        return f"VARCHAR({char_len})"
    if dt in ("NUMBER", "DECIMAL", "NUMERIC") and precision is not None:
        return f"NUMBER({precision},{scale if scale is not None else 0})"
    return dt or "UNKNOWN"


def _int_or_none(v):
    try:
        return None if v is None else int(v)
    except (TypeError, ValueError):
        return None


def _s(v) -> str:
    return "" if v is None else str(v)


# ------------------------------------------------------------ lineage parsing
def extract_view_lineage(definition: str, default_schema: str, view_schema: str, view_name: str):
    """Parse a view definition with SQLGlot (Snowflake dialect).

    Returns ``(edges, notes)``. Edges are column-level and only produced where the source
    table and column can be resolved from the SQL itself.
    """
    notes = []
    try:
        tree = sqlglot.parse_one(definition, read="snowflake")
    except (SqlglotError, ValueError) as exc:
        return [], [f"{view_schema}.{view_name}: could not parse view definition ({type(exc).__name__})"]

    select = tree.find(exp.Select)
    if select is None:
        return [], [f"{view_schema}.{view_name}: no SELECT found in definition"]

    cte_names = {c.alias_or_name.upper() for c in tree.find_all(exp.CTE)}
    alias_map = {}
    for t in select.find_all(exp.Table):
        if not t.name or t.name.upper() in cte_names:
            continue
        schema = (t.db or default_schema or "").upper()
        qualified = f"{schema}.{t.name.upper()}" if schema else t.name.upper()
        alias_map[(t.alias or t.name).upper()] = qualified
    unique_sources = set(alias_map.values())

    edges = []
    target = f"{view_schema}.{view_name}"
    for proj in select.expressions:
        if isinstance(proj, exp.Star) or (isinstance(proj, exp.Column) and isinstance(proj.this, exp.Star)):
            notes.append(f"{target}: SELECT * cannot be traced column by column")
            continue
        out_col = proj.alias_or_name.upper()
        if not out_col:
            continue
        rule = proj.this.sql(dialect="snowflake") if isinstance(proj, exp.Alias) else ""
        for col in proj.find_all(exp.Column):
            if col.table:
                source_table = alias_map.get(col.table.upper())
            elif len(unique_sources) == 1:
                source_table = next(iter(unique_sources))
            else:
                source_table = None
            if source_table is None:
                notes.append(f"{target}.{out_col}: column {col.name} could not be attributed to a table")
                continue
            detail = rule if rule and rule.upper() != col.name.upper() else "direct"
            edges.append(LineageEdge(source_table, col.name.upper(), target, out_col,
                                     EVIDENCE_VIEW, "high", detail))
    return edges, notes


def infer_name_match_edges(columns: list) -> list:
    """Weak inference: *_ID columns shared by tables, owned by the table named after the key."""
    by_col = {}
    for c in columns:
        if c.name.upper().endswith("_ID"):
            by_col.setdefault(c.name.upper(), []).append(c)
    edges = []
    for col_name, cols in by_col.items():
        owner_name = col_name[:-3]
        owners = [c for c in cols if c.table.upper() == owner_name]
        if len(owners) != 1:
            continue
        owner = owners[0]
        for c in cols:
            if c is owner or c.table.upper() == owner_name:
                continue
            edges.append(LineageEdge(f"{owner.schema}.{owner.table}", col_name,
                                     f"{c.schema}.{c.table}", col_name, EVIDENCE_NAME, "low",
                                     "Same column name; key owner inferred from table name. Not verified."))
    return edges


class MetadataService:
    def __init__(self, snowflake: SnowflakeService):
        self._sf = snowflake

    # ------------------------------------------------------------- snapshot
    def snapshot(self, database: str, schema: str | None = None) -> Snapshot:
        """Collect real metadata for one database. Partial failures are recorded, not hidden."""
        started = time.perf_counter()
        snap = Snapshot(database=database, retrieved_at=utc_now_iso())
        db = quote_identifier(database)
        try:
            with self._sf.connection() as conn:     # ONE login for the whole load
                self._collect(snap, conn, database, db, schema)
        except SnowflakeServiceError as exc:        # could not connect: report once, not per query
            snap.errors.append(("connection", exc.error_category, exc.message))
        snap.duration_ms = (time.perf_counter() - started) * 1000
        return snap

    def _collect(self, snap: Snapshot, conn, database: str, db: str, schema) -> None:
        def run(section, sql, params=None, optional=False):
            snap.queries_run += 1
            try:
                res = self._sf.run_metadata_query(sql, params, conn=conn)
                if res.truncated:
                    snap.notes.append(f"{section}: result truncated at {len(res.rows)} rows")
                return res
            except SnowflakeServiceError as exc:
                if optional and exc.error_category == CAT_NOT_FOUND:
                    # Optional sample-dataset objects: absence is information, not a failure.
                    snap.notes.append(f"{section}: not found, or not visible to this role. If you expect "
                                      f"the sample dataset here, run: python scripts/setup_snowflake.py "
                                      f"--execute")
                else:
                    snap.errors.append((section, exc.error_category, exc.message))
                return None

        # session context + databases the role can see
        try:
            snap.queries_run += 1
            snap.context = self._sf.current_context(conn=conn)
        except SnowflakeServiceError as exc:
            snap.errors.append(("context", exc.error_category, exc.message))
        try:
            snap.queries_run += 1
            snap.databases = self._sf.list_databases(conn=conn)
        except SnowflakeServiceError as exc:
            snap.errors.append(("databases", exc.error_category, exc.message))

        flt, params = "", None
        if schema:
            flt, params = " AND TABLE_SCHEMA = %s", (schema,)

        res = run("schemas", f"SELECT SCHEMA_NAME FROM {db}.INFORMATION_SCHEMA.SCHEMATA "
                             f"WHERE SCHEMA_NAME <> 'INFORMATION_SCHEMA' ORDER BY SCHEMA_NAME")
        if res:
            snap.schemas = [r[0] for r in res.rows if schema is None or r[0] == schema]

        res = run("tables",
                  f"SELECT TABLE_SCHEMA, TABLE_NAME, TABLE_TYPE, ROW_COUNT, BYTES, CREATED, "
                  f"LAST_ALTERED, COMMENT FROM {db}.INFORMATION_SCHEMA.TABLES "
                  f"WHERE TABLE_SCHEMA <> 'INFORMATION_SCHEMA'{flt} ORDER BY TABLE_SCHEMA, TABLE_NAME",
                  params)
        if res:
            snap.tables = [TableInfo(r[0], r[1], r[2], _int_or_none(r[3]), _int_or_none(r[4]),
                                     _s(r[5]), _s(r[6]), _s(r[7])) for r in res.rows]
            snap.sample_detected = any(SAMPLE_MARKER in t.comment for t in snap.tables)

        res = run("columns",
                  f"SELECT TABLE_SCHEMA, TABLE_NAME, COLUMN_NAME, ORDINAL_POSITION, DATA_TYPE, "
                  f"IS_NULLABLE, CHARACTER_MAXIMUM_LENGTH, NUMERIC_PRECISION, NUMERIC_SCALE, "
                  f"COLUMN_DEFAULT, COMMENT, IS_IDENTITY FROM {db}.INFORMATION_SCHEMA.COLUMNS "
                  f"WHERE TABLE_SCHEMA <> 'INFORMATION_SCHEMA'{flt} "
                  f"ORDER BY TABLE_SCHEMA, TABLE_NAME, ORDINAL_POSITION", params)
        if res:
            snap.columns = [ColumnInfo(r[0], r[1], r[2], int(r[3]), r[4], r[5] == "YES",
                                       _int_or_none(r[6]), _int_or_none(r[7]), _int_or_none(r[8]),
                                       _s(r[9]), _s(r[10]), len(r) > 11 and r[11] == "YES") for r in res.rows]

        self._discover_lineage(snap, db, flt, params, run)
        self._read_defect_register(snap, database, run)
        if snap.tables and not snap.sample_detected:
            snap.notes.append(f"The synthetic sample dataset ({SAMPLE_MARKER}) was not detected in "
                              f"{database}; the tables shown are whatever already exists there.")

    # ------------------------------------------------------------- lineage
    def _discover_lineage(self, snap: Snapshot, db: str, flt: str, params, run) -> None:
        edges = []
        res = run("views",
                  f"SELECT TABLE_SCHEMA, TABLE_NAME, VIEW_DEFINITION FROM {db}.INFORMATION_SCHEMA.VIEWS "
                  f"WHERE TABLE_SCHEMA <> 'INFORMATION_SCHEMA'{flt} ORDER BY TABLE_SCHEMA, TABLE_NAME",
                  params)
        if res:
            for sch, name, definition in res.rows:
                if not definition:
                    snap.notes.append(f"{sch}.{name}: view definition not visible to this role")
                    continue
                e, n = extract_view_lineage(definition, sch, sch, name)
                edges += e
                snap.notes += n

        res = run("declared mapping",
                  f"SELECT SOURCE_SCHEMA, SOURCE_TABLE, SOURCE_COLUMN, TARGET_SCHEMA, TARGET_TABLE, "
                  f"TARGET_COLUMN, TRANSFORMATION_RULE FROM {db}.GOVERNANCE.SOURCE_TO_TARGET_MAP "
                  f"ORDER BY TARGET_TABLE, TARGET_COLUMN", optional=True)
        if res:
            for r in res.rows:
                edges.append(LineageEdge(f"{r[0]}.{r[1]}", _s(r[2]), f"{r[3]}.{r[4]}", _s(r[5]),
                                         EVIDENCE_DECLARED, "declared", _s(r[6])))

        edges += infer_name_match_edges(snap.columns)
        snap.lineage = edges

    def _read_defect_register(self, snap: Snapshot, database: str, run) -> None:
        db = quote_identifier(database)
        res = run("defect register",
                  f"SELECT DEFECT_CODE, TARGET_SCHEMA, TARGET_TABLE, TARGET_COLUMN, DEFECT_TYPE, "
                  f"ROWS_AFFECTED, ROOT_CAUSE_CODE, DESCRIPTION FROM {db}.GOVERNANCE.DQ_DEFECT_LOG "
                  f"ORDER BY DEFECT_CODE", optional=True)
        if res:
            keys = ("defect_code", "schema", "table", "column", "defect_type", "rows_affected",
                    "root_cause", "description")
            snap.defects = [dict(zip(keys, r)) for r in res.rows]

    # ------------------------------------------------- structures (SQL Developer)
    def table_structures(self, refs) -> list:
        """Structure of each (database, schema, table) over ONE connection. Failures are returned per
        table (exact Snowflake message), never raised, and nothing is invented for a missing table."""
        out = []
        try:
            with self._sf.connection() as conn:
                for ref in refs:
                    out.append(self._one_structure(conn, ref))
        except SnowflakeServiceError as exc:
            return [StructureResult(tuple(r), None, exc.error_category, exc.message) for r in refs]
        return out

    def table_structure(self, database: str, schema: str, table: str) -> TableStructure:
        res = self.table_structures([(database, schema, table)])[0]
        if res.structure is None:
            raise SnowflakeServiceError(res.error_category, res.error_message)
        return res.structure

    def _one_structure(self, conn, ref) -> StructureResult:
        database, schema, table = (str(x or "").strip() for x in ref)
        if not (database and schema and table):
            return StructureResult(tuple(ref), None, "validation", "Database, schema and table are all required.")
        try:
            db = quote_identifier(database.upper())
        except ValueError as exc:
            return StructureResult(tuple(ref), None, "validation", str(exc))
        # Unquoted identifiers are stored upper-case; fall back to the exact spelling for quoted objects.
        spellings = [(schema.upper(), table.upper())]
        if (schema, table) != spellings[0]:
            spellings.append((schema, table))
        last_error = None
        for sch, tbl in spellings:
            try:
                info = self._sf.run_metadata_query(
                    f"SELECT TABLE_TYPE, ROW_COUNT FROM {db}.INFORMATION_SCHEMA.TABLES "
                    f"WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s", (sch, tbl), conn=conn)
                if not info.rows:
                    continue
                cols = self._sf.run_metadata_query(
                    f"SELECT TABLE_SCHEMA, TABLE_NAME, COLUMN_NAME, ORDINAL_POSITION, DATA_TYPE, IS_NULLABLE, "
                    f"CHARACTER_MAXIMUM_LENGTH, NUMERIC_PRECISION, NUMERIC_SCALE, COLUMN_DEFAULT, COMMENT, IS_IDENTITY "
                    f"FROM {db}.INFORMATION_SCHEMA.COLUMNS WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s "
                    f"ORDER BY ORDINAL_POSITION", (sch, tbl), conn=conn)
            except SnowflakeServiceError as exc:
                last_error = exc
                continue
            columns = tuple(ColumnInfo(r[0], r[1], r[2], int(r[3]), r[4], r[5] == "YES", _int_or_none(r[6]),
                                       _int_or_none(r[7]), _int_or_none(r[8]), _s(r[9]), _s(r[10]),
                                       len(r) > 11 and r[11] == "YES")
                            for r in cols.rows)
            notes, pk = [], ()
            try:
                pk_res = self._sf.run_metadata_query(
                    f"SHOW PRIMARY KEYS IN TABLE {db}.{quote_identifier(sch)}.{quote_identifier(tbl)}", conn=conn)
                names = [c.lower() for c in pk_res.columns]
                if pk_res.rows and "column_name" in names:
                    ci, si = names.index("column_name"), names.index("key_sequence")
                    pk = tuple(r[ci] for r in sorted(pk_res.rows, key=lambda r: int(r[si])))
            except SnowflakeServiceError as exc:
                notes.append(f"Primary key information unavailable ({exc.error_category}).")
            if info.rows[0][0] == "VIEW":
                notes.append("This is a view; it has no stored primary key.")
            return StructureResult(tuple(ref), TableStructure(
                database.upper(), sch, tbl, info.rows[0][0], _int_or_none(info.rows[0][1]), columns, pk,
                tuple(notes), utc_now_iso()))
        if last_error is not None:
            return StructureResult(tuple(ref), None, last_error.error_category, last_error.message)
        return StructureResult(tuple(ref), None, CAT_NOT_FOUND,
                               f"{database}.{schema}.{table} was not found, or is not visible to the current "
                               f"role (Snowflake does not distinguish the two).")

    def browse_database(self, database: str):
        """Schemas and tables/views of one database over one connection, for pick-lists.
        Returns (schemas, [(schema, name, type)]). Raises SnowflakeServiceError on failure."""
        db = quote_identifier(database.strip().upper())
        with self._sf.connection() as conn:
            schemas = self._sf.run_metadata_query(
                f"SELECT SCHEMA_NAME FROM {db}.INFORMATION_SCHEMA.SCHEMATA "
                f"WHERE SCHEMA_NAME <> 'INFORMATION_SCHEMA' ORDER BY SCHEMA_NAME", conn=conn)
            tables = self._sf.run_metadata_query(
                f"SELECT TABLE_SCHEMA, TABLE_NAME, TABLE_TYPE FROM {db}.INFORMATION_SCHEMA.TABLES "
                f"WHERE TABLE_SCHEMA <> 'INFORMATION_SCHEMA' ORDER BY TABLE_SCHEMA, TABLE_NAME", conn=conn)
        return [r[0] for r in schemas.rows], [(r[0], r[1], r[2]) for r in tables.rows]

    def probe_duplicate_keys(self, structure: TableStructure, columns, sample_size: int = 5) -> DuplicateKeyProbe:
        """Read-only data check: are these columns unique in the table? (Snowflake does not enforce keys.)"""
        cols = [structure.column(c) for c in columns]
        if not columns or any(c is None for c in cols):
            raise SnowflakeServiceError("validation", "All key columns must exist in the table.")
        names = [quote_identifier(c.name) for c in cols]
        key = ", ".join(names)
        table = (f"{quote_identifier(structure.database)}.{quote_identifier(structure.schema)}."
                 f"{quote_identifier(structure.name)}")
        agg = (f"WITH g AS (SELECT {key}, COUNT(*) AS C FROM {table} GROUP BY {key}) "
               f"SELECT COALESCE(SUM(C), 0), COUNT(*), COUNT_IF(C > 1), COALESCE(SUM(IFF(C > 1, C - 1, 0)), 0) FROM g")
        nulls = " OR ".join(f"{n} IS NULL" for n in names)
        with self._sf.connection() as conn:
            a = self._sf.run_metadata_query(agg, conn=conn).rows[0]
            sample = self._sf.run_metadata_query(
                f"SELECT {key}, COUNT(*) AS C FROM {table} GROUP BY {key} HAVING COUNT(*) > 1 "
                f"ORDER BY C DESC, {key} LIMIT {int(sample_size)}", conn=conn).rows
            n_null = self._sf.run_metadata_query(
                f"SELECT COUNT(*) FROM {table} WHERE {nulls}", conn=conn).rows[0][0]
        return DuplicateKeyProbe(structure.qualified, tuple(c.name for c in cols), int(a[0]), int(a[1]),
                                 int(a[2]), int(a[3]), tuple(tuple(r) for r in sample), int(n_null))

    # --------------------------------------------------------- row counts
    def exact_row_count(self, database: str, schema: str, table: str, conn=None) -> RowCount:
        """COUNT(*) on one table. Returns the exact Snowflake error if not permitted."""
        sql = (f"SELECT COUNT(*) FROM {quote_identifier(database)}.{quote_identifier(schema)}"
               f".{quote_identifier(table)}")
        try:
            res = self._sf.run_metadata_query(sql, conn=conn)
            return RowCount(schema, table, int(res.rows[0][0]))
        except SnowflakeServiceError as exc:
            return RowCount(schema, table, None, exc.error_category, exc.message)

    def exact_row_counts(self, database: str, tables: list, limit: int = 50) -> list:
        """COUNT(*) for up to ``limit`` tables/views over ONE connection; per-object errors are
        returned, not raised."""
        chosen = tables[:limit]
        try:
            with self._sf.connection() as conn:
                return [self.exact_row_count(database, t.schema, t.name, conn=conn) for t in chosen]
        except SnowflakeServiceError as exc:
            return [RowCount(t.schema, t.name, None, exc.error_category, exc.message) for t in chosen]


def is_permission_problem(category: str) -> bool:
    return category == CAT_PERMISSION
