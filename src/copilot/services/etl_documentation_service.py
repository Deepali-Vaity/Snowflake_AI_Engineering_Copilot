"""ETL Documentation workflow service (manual Claude handoff; no AI is called).

prepare  : parse the SQL with SQLGlot, read REAL metadata for the source, target and every referenced table, build the
           column lineage and the inferred source-to-target mapping
prompt   : for complex or uncertain logic only, a structured prompt for Claude Enterprise (user pastes it manually)
reply    : validated (contract, no invented columns, no "confirmed mapping" claims, no execution claims)
document : Markdown + Excel mapping + SQL reference. Inferred mappings are never described as confirmed.
Only metadata SELECTs run (via MetadataService); no data is read and no SQL from the user is ever executed here.
"""
from __future__ import annotations

import dataclasses
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

from copilot.services.audit_service import STATUS_FAILURE, STATUS_SUCCESS, AuditService
from copilot.services.etl_document import EtlDocData, build_markdown, build_sql_reference, build_workbook
from copilot.services.etl_lineage import EtlModel, EtlScript, analyze_script
from copilot.services.etl_mapping import REVIEW_CHOICES, REVIEW_NONE, MappingReport, build_mapping
from copilot.services.etl_reply_validator import EtlReply, EtlReplyValidator
from copilot.services.handoff_service import HandoffCenterService
from copilot.services.prompt_builder import HandoffPrompt, MetadataContext, table_meta_from_structure
from copilot.services.sql_developer_service import SqlDeveloperService, StructureLoad, TableRef
from copilot.utils.helpers import utc_now_iso
from copilot.utils.validators import find_sensitive_patterns

MODULE = "etl_documentation"
MAX_ITEMS_TO_EXPLAIN = 25


@dataclass
class EtlContext:
    sql: str
    script: EtlScript
    model: EtlModel | None
    mapping: MappingReport | None
    load: StructureLoad
    structures: list = field(default_factory=list)
    target_structure: object | None = None
    source_ref: TableRef | None = None
    target_ref: TableRef | None = None
    requirement: str = ""
    existing_doc: str = ""
    warnings: list = field(default_factory=list)
    prepared_at: str = ""
    metadata_enabled: bool = True

    @property
    def metadata_errors(self) -> tuple:
        return tuple((s.upper(), c, m) for s, c, m in self.load.errors) + tuple(self.load.extra_errors)


def _key(db: str, schema: str, table: str) -> tuple:
    return (db.upper(), schema.upper(), table.upper())


class EtlDocumentationService:
    def __init__(self, sqldev: SqlDeveloperService, handoff: HandoffCenterService, audit: AuditService,
                 validator: EtlReplyValidator | None = None):
        self._sd, self._hc, self._audit = sqldev, handoff, audit
        self._validator = validator or EtlReplyValidator()

    def _rec(self, op: str, status: str, start: float, category: str = "none") -> None:
        self._audit.record(MODULE, op, status, (time.perf_counter() - start) * 1000, category)

    # ----------------------------------------------------------------- prepare
    def prepare(self, sql: str, default_database: str, default_schema: str, requirement: str = "", existing_doc: str = "",
                source: TableRef | None = None, target: TableRef | None = None, load_metadata: bool = True) -> EtlContext:
        start = time.perf_counter()
        first = analyze_script(sql, ())
        refs: dict = {}
        skipped: list = []
        # a database typed into the source/target boxes also serves as the default for names written without one
        default_database = default_database or next((r.database for r in (target, source) if r is not None and r.database), "")
        default_schema = default_schema or next((r.schema for r in (target, source) if r is not None and r.schema), "")

        def add(written: str):
            parts = [p for p in written.replace('"', "").split(".") if p]
            if not parts or parts[-1].upper().startswith(("LATERAL", "(")):
                return
            db = parts[-3] if len(parts) >= 3 else default_database
            sch = parts[-2] if len(parts) >= 2 else default_schema
            if db and sch:
                refs.setdefault(_key(db, sch, parts[-1]), TableRef(db, sch, parts[-1]))
            elif written not in skipped:
                skipped.append(written)

        warnings: list = []
        if source is not None and source.complete:
            refs.setdefault(_key(*source.as_tuple()), source)
        if target is not None and target.complete:
            refs.setdefault(_key(*target.as_tuple()), target)
        for m in first.statements:
            for t in m.tables:
                if t.role in ("source", "target"):
                    add(t.written or t.name)
        if load_metadata and skipped:
            warnings.append("Metadata was not read for " + ", ".join(skipped) + ": the name has no database/schema and no default is "
                            "configured. Write the full DATABASE.SCHEMA.TABLE name or enter the source and target tables above.")
        load = StructureLoad(loaded_at=utc_now_iso())
        structures: list = []
        if load_metadata and refs:
            results = self._sd.metadata.table_structures([r.as_tuple() for r in refs.values()])
            for ref, res in zip(refs.values(), results):
                if res.structure is not None:
                    structures.append(res.structure)
                else:
                    load.extra_errors.append((f"{ref.database}.{ref.schema}.{ref.table}".upper(), res.error_category, res.error_message))
        load.extra = list(structures)
        script = analyze_script(sql, structures)
        want = f"{target.schema}.{target.table}" if target is not None and target.complete else ""
        model = script.pick(want)
        mapping, tgt = None, None
        if model is not None:
            tname = model.target or want
            tgt = next((s for s in structures if tname and [s.database.upper(), s.schema.upper(), s.name.upper()][-len(tname.split(".")):]
                        == [p.upper() for p in tname.split(".")]), None)
            if tgt is None and target is not None and target.complete:
                tgt = next((s for s in structures if _key(s.database, s.schema, s.name) == _key(*target.as_tuple())), None)
            mapping = build_mapping(model, structures, tgt, want)
            if want and model.target and model.target.upper().split(".")[-1] != target.table.upper():
                warnings.append(f"The SQL loads {model.target.upper()}, which differs from the target you entered ({target.schema}.{target.table}). "
                                "The mapping follows the SQL.")
            if source is not None and source.complete and not any(
                    t.upper().split(".")[-1] == source.table.upper() for t in model.source_tables):
                warnings.append(f"The source table you entered ({source.schema}.{source.table}) is not referenced by the SQL.")
            if len(script.statements) > 1:
                warnings.append(f"The script has {len(script.statements)} data-loading statements; the one loading "
                                f"{(model.target or 'the target').upper()} is documented. Document the others separately.")
        elif script.error:
            warnings.append(script.error)
        ctx = EtlContext(sql, script, model, mapping, load, structures, tgt, source, target, requirement, existing_doc, warnings,
                         utc_now_iso(), load_metadata)
        bad = bool(load.extra_errors) or bool(script.error)
        self._rec("etl_prepare", STATUS_FAILURE if bad else STATUS_SUCCESS, start,
                  (load.extra_errors[0][1] if load.extra_errors else "input") if bad else "none")
        return ctx

    # ------------------------------------------------------------------ prompt
    @staticmethod
    def items_to_explain(ctx: EtlContext) -> list:
        return [r.target_column for r in ctx.mapping.complex_rows][:MAX_ITEMS_TO_EXPLAIN] if ctx.mapping else []

    @staticmethod
    def mapping_summary(ctx: EtlContext) -> str:
        mp, m = ctx.mapping, ctx.model
        lines = ["INFERRED by this application from the SQL and Snowflake metadata. Not confirmed. "
                 f"Statement: {m.kind}; target {mp.target_name or 'not identified'}; basis: {mp.basis}.", ""]
        lines.append("Target column <- source columns | kind | certainty | reasons it is uncertain")
        for r in mp.rows:
            lines.append(f"- {r.target_column} <- {', '.join(s.split('.', 1)[-1] for s in r.source_columns) or '(none)'} | {r.kind} | "
                         f"{r.certainty}" + (f" | {'; '.join(r.reasons)}" if r.reasons else ""))
        if mp.unmapped_target:
            lines.append("Target columns not loaded: " + ", ".join(u.column for u in mp.unmapped_target))
        for j in m.joins:
            lines.append(f"Join: {j.kind} {j.table} {j.alias} ON {j.condition or '(none)'}")
        for f in m.filters:
            lines.append(f"Filter ({f.clause}): {f.text}")
        return "\n".join(lines)

    def metadata_context(self, ctx: EtlContext) -> MetadataContext:
        src = [s for s in ctx.structures if ctx.target_structure is None or s is not ctx.target_structure]
        return MetadataContext(
            source=tuple(table_meta_from_structure(s) for s in src),
            target=(table_meta_from_structure(ctx.target_structure),) if ctx.target_structure is not None else (),
            origin="snowflake_information_schema" if ctx.structures else "none", retrieved_at=ctx.load.loaded_at)

    def create_prompt(self, ctx: EtlContext, requirement: str, items: list | None = None, existing_doc: str = "") -> HandoffPrompt:
        start = time.perf_counter()
        if ctx.mapping is None or ctx.model is None:
            raise ValueError("There is no analysed ETL statement to describe.")
        items = list(items) if items is not None else self.items_to_explain(ctx)
        if not items:
            raise ValueError("No complex or uncertain columns were selected, so there is nothing to ask Claude.")
        inputs = {"requirement": requirement, "etl_code": ctx.sql, "mapping_summary": self.mapping_summary(ctx),
                  "items_to_explain": "\n".join(f"- {c}" for c in items), "existing_documentation": existing_doc}
        try:
            prompt = self._hc.create_prompt("ETL_DOCUMENTATION", inputs, self.metadata_context(ctx))
        except Exception as exc:
            self._rec("etl_prompt", "REJECTED", start, getattr(exc, "error_category", "input"))
            raise
        self._rec("etl_prompt", STATUS_SUCCESS, start)
        return prompt

    # ------------------------------------------------------------------- reply
    def check_reply(self, prompt: HandoffPrompt, ctx: EtlContext, text: str, origin_confirmed: bool = False,
                    expected: list | None = None) -> EtlReply:
        start = time.perf_counter()
        base = self._hc.submit_and_validate(prompt, text, origin_confirmed)
        known = [r.target_column for r in ctx.mapping.rows] if ctx.mapping else []
        reply = self._validator.check(prompt, expected if expected is not None else self.items_to_explain(ctx), known, text, base)
        bad = reply.status in ("INVALID", "MISSING")
        self._rec("etl_reply", STATUS_FAILURE if bad else STATUS_SUCCESS, start, "response_format" if bad else "none")
        return reply

    # ---------------------------------------------------------------- document
    @staticmethod
    def with_decisions(mapping: MappingReport, decisions: dict | None = None, explanations: dict | None = None) -> MappingReport:
        """A copy of the mapping with reviewer decisions and MANUAL explanations applied. The app never sets a decision itself."""
        decisions, explanations = decisions or {}, explanations or {}
        rows = []
        for r in mapping.rows:
            d = decisions.get(r.target_column, r.review)
            rows.append(dataclasses.replace(r, review=d if d in REVIEW_CHOICES else REVIEW_NONE,
                                            explanation=explanations.get(r.target_column, r.explanation)))
        return dataclasses.replace(mapping, rows=rows)

    def document_data(self, ctx: EtlContext, decisions: dict | None = None, explanations: dict | None = None,
                      explanation_origin: str = "", open_questions=()) -> EtlDocData:
        if ctx.mapping is None or ctx.model is None:
            raise ValueError("There is no analysed ETL statement to document.")
        mp = self.with_decisions(ctx.mapping, decisions, explanations)
        return EtlDocData(
            ctx.sql, ctx.model, mp, ctx.structures, utc_now_iso(), ctx.target_structure, ctx.requirement, ctx.existing_doc,
            ctx.script.other, ctx.metadata_errors, ctx.load.loaded_at, dict(explanations or {}), explanation_origin, tuple(open_questions))

    @staticmethod
    def sensitive_warnings(ctx: EtlContext) -> list:
        out = []
        for label, text in (("SQL", ctx.sql), ("business requirement", ctx.requirement), ("existing documentation", ctx.existing_doc)):
            hits = find_sensitive_patterns(text or "")
            if hits:
                out.append(f"The {label} contains credential-like text ({', '.join(sorted(set(str(h) for h in hits)))[:80]}). "
                           "Remove it before the document is shared.")
        return out

    def export(self, data: EtlDocData) -> dict:
        start = time.perf_counter()
        try:
            files = {"md": build_markdown(data), "xlsx": build_workbook(data), "sql": build_sql_reference(data)}
        except Exception as exc:
            self._rec("etl_export", STATUS_FAILURE, start, "other")
            raise
        self._rec("etl_export", STATUS_SUCCESS, start)
        return files

    def save(self, data: EtlDocData, outputs_dir: Path) -> list:
        """Write the three files under outputs/documentation/<timestamp>_<target>/ (user-triggered)."""
        files = self.export(data)
        safe = re.sub(r"[^A-Za-z0-9_]+", "_", data.mapping.target_name or "etl").strip("_")[:60] or "etl"
        folder = Path(outputs_dir) / "documentation" / f"{utc_now_iso()[:19].replace(':', '').replace('-', '')}_{safe}"
        folder.mkdir(parents=True, exist_ok=True)
        paths = []
        for ext, content in files.items():
            p = folder / f"etl_documentation_{safe}.{ext}"
            if isinstance(content, bytes):
                p.write_bytes(content)
            else:
                p.write_text(content, encoding="utf-8")
            paths.append(p)
        self._audit.record(MODULE, "etl_save", STATUS_SUCCESS, 0)
        return paths

    def record_download(self, kind: str) -> None:
        self._audit.record(MODULE, f"download_{kind}"[:60], STATUS_SUCCESS, 0)

    def history(self, limit: int = 100) -> list:
        return [r for r in self._audit.read_all() if r.module == MODULE][-limit:]
