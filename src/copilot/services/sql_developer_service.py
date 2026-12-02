"""SQL Developer workflow service (manual Claude handoff; no AI is called).

Flow: load real structures -> compare -> build prompt -> (user takes it to Claude Enterprise) -> accept the
returned SQL -> analyse -> optionally compile-check (EXPLAIN) -> execute ONLY an approved single SELECT.
DDL and DML are never executed here; they can only be downloaded and run manually in Snowflake.
Audit records hold operation metadata only; SQL text and data never reach the audit log.
"""
from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass, field

from copilot.services.audit_service import STATUS_FAILURE, STATUS_REJECTED, STATUS_SUCCESS, AuditService
from copilot.services.handoff_service import HandoffCenterService
from copilot.services.metadata_service import DuplicateKeyProbe, MetadataService, TableStructure
from copilot.services.prompt_builder import HandoffPrompt, MetadataContext, table_meta_from_structure
from copilot.services.response_validator import parse_markdown, SQL_LANGS
from copilot.services.snowflake_service import (
    ExplainResult, QueryResult, SnowflakeService, SnowflakeServiceError,
)
from copilot.services.sql_analysis import DISCLAIMER, AnalysisReport, SqlAnalyzer
from copilot.services.sql_validator import validate_sql
from copilot.services.structure_compare import StructureComparison, compare_structures
from copilot.utils.helpers import utc_now_iso

MODULE = "sql_developer"
PREVIEW_DEFAULT_ROWS = 100


class ExecutionRefused(PermissionError):
    """Raised when a statement is not eligible for execution or was not approved. Nothing was sent."""
    error_category = "validation"


@dataclass(frozen=True)
class TableRef:
    database: str
    schema: str
    table: str

    def as_tuple(self) -> tuple:
        return (self.database.strip(), self.schema.strip(), self.table.strip())

    @property
    def complete(self) -> bool:
        return all(self.as_tuple())


@dataclass
class StructureLoad:
    source: TableStructure | None = None
    target: TableStructure | None = None
    comparison: StructureComparison | None = None
    errors: list = field(default_factory=list)       # (side, category, exact message)
    loaded_at: str = ""
    extra: list = field(default_factory=list)        # structures of other tables the SQL references
    extra_errors: list = field(default_factory=list)  # (table reference, category, exact message)

    @property
    def structures(self) -> list:
        return [s for s in (self.source, self.target) if s is not None] + list(self.extra)


@dataclass(frozen=True)
class Approval:
    """User approval bound to the exact statement text (hash). Changing one character voids it."""
    sql_sha256: str
    approved_at: str


def sql_fingerprint(sql: str) -> str:
    return hashlib.sha256((sql or "").strip().encode("utf-8")).hexdigest()


def apply_preview_limit(sql: str, rows: int) -> str:
    """Wrap a SELECT so only the first ``rows`` rows are returned (the query itself is unchanged)."""
    body = sql.strip().rstrip(";").strip()
    return f"SELECT * FROM (\n{body}\n) LIMIT {int(rows)}"


def split_statements(sql_text: str) -> list:
    """One entry per statement. A single statement is returned untouched (original text and comments); a
    multi-statement block is split and each statement regenerated (reformatted, comments dropped) so each can
    be analysed, gated and exported on its own. Unparsable text is returned as-is for the analyzer to report."""
    from sqlglot.errors import SqlglotError
    from copilot.services.sql_validator import parse_statements
    try:
        parsed = parse_statements(sql_text)
    except SqlglotError:
        return [sql_text.strip()]
    if len(parsed) <= 1:
        return [sql_text.strip()]
    return [p.sql(dialect="snowflake", pretty=True) for p in parsed]


def extract_sql_blocks(text: str) -> list:
    """SQL from pasted text: ```sql blocks if any; otherwise, text with no code fences at all is ONE block."""
    parsed = parse_markdown(text or "")
    blocks = [b.content.strip("\n") for b in parsed.code_blocks if b.lang in SQL_LANGS and b.content.strip()]
    if blocks:
        return blocks
    if not parsed.code_blocks and (text or "").strip():
        return [text.strip()]
    return []


class SqlDeveloperService:
    def __init__(self, metadata: MetadataService, snowflake: SnowflakeService, handoff: HandoffCenterService,
                 audit: AuditService):
        self._meta, self._sf, self._hc, self._audit = metadata, snowflake, handoff, audit

    @property
    def snowflake(self):
        return self._sf

    @property
    def metadata(self):
        return self._meta

    # ------------------------------------------------------------ audit helper
    def _rec(self, op: str, status: str, start: float, category: str = "none") -> None:
        self._audit.record(MODULE, op, status, (time.perf_counter() - start) * 1000, category)

    # ------------------------------------------------------------- structures
    def load_structures(self, source: TableRef, target: TableRef | None = None) -> StructureLoad:
        start = time.perf_counter()
        load = StructureLoad(loaded_at=utc_now_iso())
        refs = [("source", source)] + ([("target", target)] if target is not None and target.complete else [])
        for side, ref in refs:
            if not ref.complete:
                load.errors.append((side, "validation", f"The {side} database, schema and table are all required."))
        todo = [(s, r) for s, r in refs if r.complete]
        if todo:
            results = self._meta.table_structures([r.as_tuple() for _, r in todo])
            for (side, _), res in zip(todo, results):
                if res.structure is None:
                    load.errors.append((side, res.error_category, res.error_message))
                elif side == "source":
                    load.source = res.structure
                else:
                    load.target = res.structure
        first = load.errors[0][1] if load.errors else "none"
        self._rec("metadata_retrieval", STATUS_FAILURE if load.errors else STATUS_SUCCESS, start, first)
        if load.source is not None and load.target is not None:
            t0 = time.perf_counter()
            load.comparison = compare_structures(load.source, load.target)
            self._rec("structure_comparison", STATUS_SUCCESS, t0)
        return load

    def unknown_table_refs(self, reports, load: StructureLoad | None) -> list:
        """Tables referenced by analysed SQL whose structure has not been loaded. 1-part names use the source
        schema, 2-part names the source database. DDL targets (objects being created) are not included."""
        if load is None or load.source is None:
            return []
        known = {(s.database.upper(), s.schema.upper(), s.name.upper()) for s in load.structures}
        failed = {r.upper() for r, _, _ in load.extra_errors}
        out, seen = [], set()
        for rep in reports:
            for st in rep.statements:
                if st.kind in ("CREATE", "DROP", "ALTER", "TRUNCATE"):
                    continue
                for ref in st.tables:
                    parts = ref.split(".")
                    name = parts[-1]
                    schema = parts[-2] if len(parts) >= 2 else load.source.schema
                    db = parts[-3] if len(parts) >= 3 else load.source.database
                    key = (db.upper(), schema.upper(), name.upper())
                    if key in known or key in seen or ".".join(key) in failed:
                        continue
                    seen.add(key)
                    out.append(TableRef(db, schema, name))
        return out

    def load_additional(self, load: StructureLoad, refs) -> StructureLoad:
        """Fetch the structures of extra referenced tables (one connection) and add them to ``load``."""
        start = time.perf_counter()
        results = self._meta.table_structures([r.as_tuple() for r in refs]) if refs else []
        for ref, res in zip(refs, results):
            if res.structure is not None:
                load.extra.append(res.structure)
            else:
                load.extra_errors.append((f"{ref.database}.{ref.schema}.{ref.table}".upper(),
                                          res.error_category, res.error_message))
        bad = [r for r in results if r.structure is None]
        self._rec("metadata_retrieval", STATUS_FAILURE if bad else STATUS_SUCCESS, start,
                  bad[0].error_category if bad else "none")
        return load

    def build_context(self, load: StructureLoad) -> MetadataContext:
        if load.source is None:
            raise ValueError("Source metadata is required.")
        comparison = tuple(load.comparison.lines()) if load.comparison else ()
        return MetadataContext(
            source=(table_meta_from_structure(load.source),),
            target=(table_meta_from_structure(load.target),) if load.target else (),
            origin="snowflake_information_schema", retrieved_at=load.loaded_at or load.source.retrieved_at,
            comparison=comparison)

    # ----------------------------------------------------------------- prompt
    def create_prompt(self, load: StructureLoad, inputs: dict, business_context: str | None = None) -> HandoffPrompt:
        start = time.perf_counter()
        try:
            prompt = self._hc.create_prompt("SQL_GENERATION", inputs, self.build_context(load), business_context)
        except Exception as exc:
            self._rec("prompt_generation", STATUS_REJECTED, start, getattr(exc, "error_category", "input"))
            raise
        self._rec("prompt_generation", STATUS_SUCCESS, start)
        return prompt

    # --------------------------------------------------------------- analysis
    def analyzer(self, load: StructureLoad | None) -> SqlAnalyzer:
        return SqlAnalyzer(load.structures if load else ())

    def analyze(self, sql_text: str, load: StructureLoad | None) -> AnalysisReport:
        start = time.perf_counter()
        report = self.analyzer(load).analyze(sql_text)
        bad = bool(report.errors) or not report.syntax_valid
        self._rec("sql_analysis", STATUS_FAILURE if bad else STATUS_SUCCESS, start, "validation" if bad else "none")
        return report

    # ------------------------------------------------------ compile check / run
    def explain(self, sql: str) -> ExplainResult:
        """Snowflake compiles the statement (EXPLAIN) without running it. Only a single SELECT is ever sent."""
        start = time.perf_counter()
        try:
            res = self._sf.explain_select(sql)
        except SnowflakeServiceError as exc:
            self._rec("sql_explain", STATUS_REJECTED, start, exc.error_category)
            raise
        self._rec("sql_explain", STATUS_SUCCESS if res.ok else STATUS_FAILURE, start,
                  "none" if res.ok else res.error_category)
        return res

    def approve(self, sql: str, report: AnalysisReport | None = None, acknowledge_errors: bool = False) -> Approval:
        """Record the user's approval of THIS statement. Refuses anything but one read-only SELECT. If the static
        analysis found errors (for example a cartesian join), approval additionally needs ``acknowledge_errors``."""
        v = validate_sql(sql)
        if not v.is_executable:
            raise ExecutionRefused(v.message)
        if report is not None and report.errors and not acknowledge_errors:
            raise ExecutionRefused(f"The analysis reported {len(report.errors)} error(s) for this statement "
                                   f"(for example: {report.errors[0].message[:100]}). Tick the acknowledgement to "
                                   f"run it anyway.")
        return Approval(sql_fingerprint(sql), utc_now_iso())

    def execute(self, sql: str, approval: Approval | None, preview_rows: int | None = None,
                use_cached_result: bool = True, query_tag_suffix: str = "") -> QueryResult:
        """Run an approved single SELECT through the read-only execution service and return real results.
        ``use_cached_result=False`` is for timing measurements (see the optimizer): it disables the result cache."""
        start = time.perf_counter()
        v = validate_sql(sql)
        if not v.is_executable:
            self._rec("sql_execution", STATUS_REJECTED, start, "validation")
            raise ExecutionRefused(f"Not executed. {v.message} Only a single read-only SELECT can run here; "
                                   f"download DDL/DML and run it manually in Snowflake.")
        if approval is None or approval.sql_sha256 != sql_fingerprint(sql):
            self._rec("sql_execution", STATUS_REJECTED, start, "validation")
            raise ExecutionRefused("Not executed. This exact statement has not been approved "
                                   "(the SQL changed since approval, or no approval was given).")
        run_sql = apply_preview_limit(sql, preview_rows) if preview_rows else sql
        try:
            result = self._sf.execute_select(run_sql, use_cached_result=use_cached_result, query_tag_suffix=query_tag_suffix)
        except SnowflakeServiceError as exc:
            self._rec("sql_execution", STATUS_FAILURE, start, exc.error_category)
            raise
        self._rec("sql_execution", STATUS_SUCCESS, start)
        return result

    def probe_duplicates(self, structure: TableStructure, columns) -> DuplicateKeyProbe:
        start = time.perf_counter()
        try:
            probe = self._meta.probe_duplicate_keys(structure, columns)
        except SnowflakeServiceError as exc:
            self._rec("key_probe", STATUS_FAILURE, start, exc.error_category)
            raise
        self._rec("key_probe", STATUS_SUCCESS, start)
        return probe

    # ------------------------------------------------------------------ export
    def record_download(self, kind: str = "script") -> None:
        self._audit.record(MODULE, f"download_{kind}"[:60], STATUS_SUCCESS, 0)

    @staticmethod
    def export_script(statements, provenance: str, handoff_id: str = "", origin_confirmed: bool = False,
                      validation_status: str = "") -> str:
        """Download text for one or more analysed statements. ``statements`` = [(index, sql, kind, category,
        n_errors, n_warnings)]. The header states provenance and that nothing was executed."""
        n_err = sum(s[4] for s in statements)
        n_warn = sum(s[5] for s in statements)
        head = [f"-- SQL Developer export | {provenance}" + (f" | handoff {handoff_id}" if handoff_id else ""),
                f"-- Origin confirmed by the user: {'yes' if origin_confirmed else 'no'}"
                + (f" | response validation: {validation_status}" if validation_status else ""),
                f"-- Exported {utc_now_iso()} UTC | static analysis: {n_err} error(s), {n_warn} warning(s)",
                "-- NOT EXECUTED BY THIS APPLICATION. " + DISCLAIMER[:150].rstrip() + "...",
                "-- Any DDL/DML below must be reviewed and run manually in Snowflake, outside this application.", ""]
        body = []
        for idx, sql, kind, category, _, _ in statements:
            body.append(f"-- ---- Statement {idx}: {kind} ({category}) ----")
            if category != "SELECT":
                body.append("-- REVIEW REQUIRED BEFORE EXECUTION (changes data or structures)")
            text = sql.strip().rstrip(";").strip()
            body.append(text + ";")
            body.append("")
        return "\n".join(head + body)

    # ----------------------------------------------------------------- history
    def history(self, limit: int = 50) -> list:
        return [r for r in reversed(self._audit.read_all()) if r.module == MODULE][:limit]
