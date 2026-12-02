"""Builds Claude Handoff Center prompts. Pure text assembly: no AI, network or Snowflake access.

Metadata enters a prompt only as structure (table and column names, types, nullability, lineage
evidence). Row data is never included.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field

from copilot.services.handoff_templates import (
    COMMON_CONSTRAINTS, COMMON_VALIDATION, DEFAULT_BUSINESS_CONTEXT, get_template,
)
from copilot.services.prompt_service import (
    END_MARKER, HANDOFF_ID_LABEL, RESPONSE_SECTIONS, PromptError, PromptService, SensitiveContentError,
)
from copilot.utils.helpers import new_id, utc_now_iso
from copilot.utils.validators import find_sensitive_patterns

MAX_INPUT_CHARS = 100_000
WARN_PROMPT_CHARS = 40_000
MAX_COLUMNS_IN_PROMPT = 300
MAX_LINEAGE_EDGES = 60


@dataclass(frozen=True)
class TableMeta:
    database: str
    schema: str
    name: str
    table_type: str = "BASE TABLE"
    row_count: int | None = None
    columns: tuple = ()          # (name, data_type, nullable)

    @property
    def qualified(self) -> str:
        return f"{self.schema}.{self.name}"


@dataclass(frozen=True)
class MetadataContext:
    source: tuple = ()
    target: tuple = ()
    lineage: tuple = ()          # rendered, evidence-labelled lines
    origin: str = "none"         # snowflake_information_schema | manual | none
    retrieved_at: str = ""
    manual_text: str = ""
    truncated: bool = False
    comparison: tuple = ()       # lines computed by the application from the two structures

    @property
    def table_names(self) -> list:
        return [t.qualified for t in self.source + self.target]


def table_meta_from_structure(structure) -> "TableMeta":
    """TableMeta from a TableStructure (see metadata_service); structure only, never row data."""
    return TableMeta(structure.database, structure.schema, structure.name, structure.table_type,
                     structure.row_count, tuple((c.name, c.display_type, c.nullable) for c in structure.columns))


def metadata_from_snapshot(snapshot, source_names, target_names, include_lineage: bool = True) -> MetadataContext:
    """Build a context from a real ``Snapshot`` (names are 'SCHEMA.TABLE'). Unknown names are an error."""
    by_name = {f"{t.schema}.{t.name}": t for t in snapshot.tables}
    budget = MAX_COLUMNS_IN_PROMPT
    truncated = False

    def convert(names):
        nonlocal budget, truncated
        out = []
        for n in names:
            if n not in by_name:
                raise PromptError(f"Table {n!r} is not in the loaded Snowflake metadata.")
            t = by_name[n]
            cols = snapshot.columns_of(t.schema, t.name)
            if len(cols) > budget:
                cols, truncated = cols[:max(budget, 0)], True
            budget -= len(cols)
            out.append(TableMeta(snapshot.database, t.schema, t.name, t.table_type, t.row_count,
                                 tuple((c.name, c.display_type, c.nullable) for c in cols)))
        return tuple(out)

    source, target = convert(source_names), convert(target_names)
    lineage = ()
    if include_lineage:
        chosen = {t.qualified for t in source + target}
        edges = [e for e in snapshot.lineage
                 if e.source_table in chosen or e.target_table in chosen]
        lineage = tuple(f"{e.source_table}.{e.source_column} -> {e.target_table}.{e.target_column} "
                        f"[{e.evidence}, {e.confidence}]" for e in edges[:MAX_LINEAGE_EDGES])
        if len(edges) > MAX_LINEAGE_EDGES:
            truncated = True
    return MetadataContext(source, target, lineage, "snowflake_information_schema",
                           snapshot.retrieved_at, truncated=truncated)


@dataclass(frozen=True)
class HandoffPrompt:
    handoff_id: str
    workflow_key: str
    text: str
    created_at: str
    metadata_tables: tuple = ()
    metadata_origin: str = "none"
    warnings: tuple = field(default_factory=tuple)
    supplied_inputs: tuple = ()          # names of the inputs the user actually filled in

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.text.encode("utf-8")).hexdigest()


def _fence(text: str) -> str:
    longest = max((len(m) for m in re.findall(r"`+", text)), default=0)
    return "`" * max(3, longest + 1)


def _render_table(t: TableMeta) -> list:
    rows = f", ~{t.row_count} rows (Snowflake table metadata)" if t.row_count is not None else ""
    out = [f"### {t.database}.{t.qualified} ({t.table_type}{rows})",
           "| Column | Type | Nullable |", "|---|---|---|"]
    out += [f"| {n} | {ty} | {'YES' if nl else 'NO'} |" for n, ty, nl in t.columns]
    return out + [""]


class PromptBuilder:
    def __init__(self, prompt_service: PromptService):
        self._prompts = prompt_service

    def build(self, workflow_key: str, inputs: dict, metadata: MetadataContext | None = None,
              business_context: str | None = None, handoff_id: str | None = None) -> HandoffPrompt:
        try:
            tpl = get_template(workflow_key)
        except KeyError as exc:
            raise PromptError(str(exc)) from None
        inputs = {k: (v or "") for k, v in (inputs or {}).items()}
        allowed = {i.name for i in tpl.inputs}
        unexpected = sorted(set(inputs) - allowed)
        if unexpected:
            raise PromptError(f"Unexpected input(s) for {workflow_key}: {', '.join(unexpected)}")
        for spec in tpl.inputs:
            if spec.required and not inputs.get(spec.name, "").strip():
                raise PromptError(f"{spec.label} is required.")
            if len(inputs.get(spec.name, "")) > MAX_INPUT_CHARS:
                raise PromptError(f"{spec.label} is longer than {MAX_INPUT_CHARS:,} characters.")

        metadata = metadata or MetadataContext()
        context_text = (business_context if business_context is not None else DEFAULT_BUSINESS_CONTEXT).strip()
        meta_blob = "\n".join([metadata.manual_text, *metadata.lineage,
                               *(f"{t.qualified} " + " ".join(c[0] for c in t.columns)
                                 for t in metadata.source + metadata.target)])
        hits = find_sensitive_patterns("\n".join([*inputs.values(), context_text, meta_blob]))
        if hits:
            raise SensitiveContentError(
                "Inputs appear to contain credentials (" + ", ".join(hits) + "). Remove them first.")

        hid = handoff_id or new_id("hand")
        created = utc_now_iso()
        warnings = []
        L = [self._prompts.system_instructions(), "---",
             f"# CLAUDE HANDOFF REQUEST: {tpl.title}",
             f"{HANDOFF_ID_LABEL} {hid}", f"Workflow: {tpl.key}", f"Generated: {created} UTC", "",
             "## 1. Persona", tpl.persona, "",
             "## 2. Business context", context_text or "Not provided.", "",
             "## 3. Task", tpl.task, "",
             "## 4. Input data (verbatim, unmodified)"]
        for spec in tpl.inputs:
            value = inputs.get(spec.name, "").rstrip()
            if not value.strip():
                continue
            fence = _fence(value)
            L += [f"### {spec.label}", f"{fence}text", value, fence, ""]

        for number, title, tables, needed in (("5", "Source metadata", metadata.source, tpl.needs_source_metadata),
                                              ("6", "Target metadata", metadata.target, tpl.needs_target_metadata)):
            L.append(f"## {number}. {title}")
            if tables:
                origin = ("Live Snowflake INFORMATION_SCHEMA, retrieved " + metadata.retrieved_at + " UTC."
                          if metadata.origin == "snowflake_information_schema" else "")
                if origin:
                    L.append(origin)
                for t in tables:
                    L += _render_table(t)
            elif metadata.manual_text.strip() and number == "5":
                L += ["Entered manually by the user; not verified against Snowflake.",
                      "```text", metadata.manual_text.strip(), "```", ""]
            else:
                L += ["None supplied." + (" State the assumptions you make about this side." if needed else
                                          " (Not required for this workflow.)"), ""]
                if needed:
                    warnings.append(f"No {title.lower()} attached; Claude will have to assume structures.")
        if metadata.lineage:
            L += ["### Known lineage (evidence-labelled; weak evidence is marked 'low')"]
            L += [f"- {line}" for line in metadata.lineage] + [""]
        if metadata.comparison:
            L += ["### Source-to-target structure comparison (computed by this application from the metadata above; "
                  "matching is by column name and the type rules are heuristics, so treat it as a hint)"]
            L += [f"- {line.lstrip('- ').strip()}" for line in metadata.comparison] + [""]
        if metadata.truncated:
            warnings.append("Metadata was truncated to keep the prompt manageable.")

        L += ["## 7. Technical constraints"]
        L += [f"- {c}" for c in (*COMMON_CONSTRAINTS, *tpl.constraints)] + [""]
        L += ["## 8. Expected format",
              f"Start with the line `{HANDOFF_ID_LABEL} {hid}`, then use these level-2 headings in this order: "
              + ", ".join(f"`## {s}`" for s in RESPONSE_SECTIONS) + ".",
              "The `## Result` section must contain:"]
        L += [f"- {r}" for r in tpl.result_format]
        L += [f"End with the exact final line `{END_MARKER}`.", ""]
        L += ["## 9. Validation requirements"]
        L += [f"- {v}" for v in (*COMMON_VALIDATION, *tpl.validation)]
        if tpl.min_sql_blocks:
            L += [f"- The response must include at least {tpl.min_sql_blocks} ```sql block(s)."]
        if tpl.requires_table:
            L += ["- The response must include the required Markdown table."]
        text = "\n".join(L) + "\n"
        if len(text) > WARN_PROMPT_CHARS:
            warnings.append(f"Prompt is {len(text):,} characters; very long pastes may be truncated by the "
                            f"chat interface. Consider trimming inputs.")
        return HandoffPrompt(hid, tpl.key, text, created, tuple(metadata.table_names),
                             metadata.origin if (metadata.source or metadata.target) else
                             ("manual" if metadata.manual_text.strip() else "none"), tuple(warnings),
                             tuple(n for n, v in inputs.items() if v.strip()))
