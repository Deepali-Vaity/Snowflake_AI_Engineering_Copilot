"""Builds structured prompts for manual handoff to Claude Enterprise.

The service only assembles text. It never contacts any AI system.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from copilot.utils.helpers import new_id, utc_now_iso
from copilot.utils.validators import find_sensitive_patterns

RESPONSE_SECTIONS = ("Summary", "Result", "Assumptions", "Risks and Validation")
END_MARKER = "<<END-OF-RESPONSE>>"
HANDOFF_ID_LABEL = "HANDOFF-ID:"

# Task instructions per module key. Phase 1 supplies the prompt contract only.
TASKS = {
    "sql_developer": ("SQL Developer",
                      "Write Snowflake SQL that satisfies the requirement. Explain the approach, "
                      "list the tables and columns used, and note performance considerations."),
    "sql_optimizer": ("SQL Optimizer",
                      "Analyse the supplied SQL for performance. Identify issues (scans, joins, "
                      "spilling, clustering, pruning), propose a rewritten query and explain the "
                      "expected effect. State that gains are expected, not measured."),
    "etl_documentation": ("ETL Documentation",
                          "Produce clear documentation for the supplied ETL/ELT code: purpose, "
                          "sources, targets, transformations, dependencies, schedule and failure modes."),
    "data_quality": ("Data Quality & RCA",
                     "Propose data quality checks and, where an incident is described, a ranked "
                     "root-cause analysis with the SQL needed to confirm or reject each hypothesis."),
    "migration": ("SQL Migration",
                  "Convert the supplied SQL from the stated source dialect to Snowflake SQL. List "
                  "constructs without a direct equivalent and the manual follow-up required."),
    "log_analyzer": ("Log Analyzer",
                     "Analyse the supplied logs: identify errors, probable causes, timeline and "
                     "recommended next steps. Quote only lines present in the logs."),
    "test_generator": ("Test Generator",
                       "Generate test cases and validation SQL for the supplied object or "
                       "transformation, covering happy path, edge cases and data quality rules."),
    "orchestrator": ("Agent Orchestrator",
                     "Break the stated goal into ordered steps across the available copilot "
                     "modules and state the inputs and outputs of each step."),
}


class PromptError(ValueError):
    error_category = "input"


class SensitiveContentError(PromptError):
    """Raised when inputs appear to contain credentials."""


@dataclass(frozen=True)
class BuiltPrompt:
    handoff_id: str
    module_key: str
    text: str
    created_at: str
    warnings: tuple = field(default_factory=tuple)


class PromptService:
    def __init__(self, prompts_dir):
        self.prompts_dir = Path(prompts_dir)

    # ------------------------------------------------------------------
    def system_instructions(self) -> str:
        path = self.prompts_dir / "system_instructions.md"
        try:
            return path.read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise PromptError(f"System instructions not found at {path}") from exc

    @staticmethod
    def module_keys() -> list:
        return list(TASKS)

    # ------------------------------------------------------------------
    def build_prompt(self, module_key: str, user_inputs: dict, metadata=None,
                     handoff_id=None) -> BuiltPrompt:
        if module_key not in TASKS:
            raise PromptError(f"Unknown module: {module_key!r}")
        if not isinstance(user_inputs, dict) or not any(
                str(v).strip() for v in user_inputs.values() if v is not None):
            raise PromptError("User requirements must not be empty.")

        meta_text = json.dumps(metadata, indent=2, sort_keys=True, default=str) if metadata else ""
        scan_text = "\n".join([str(v) for v in user_inputs.values() if v is not None] + [meta_text])
        hits = find_sensitive_patterns(scan_text)
        if hits:
            raise SensitiveContentError(
                "Inputs appear to contain credentials (" + ", ".join(hits) + "). "
                "Remove them before generating a prompt.")

        title, task = TASKS[module_key]
        hid = handoff_id or new_id("hand")
        created = utc_now_iso()

        parts = [
            self.system_instructions(),
            "---",
            f"# REQUEST: {title}",
            f"{HANDOFF_ID_LABEL} {hid}",
            f"Module: {module_key}",
            f"Generated: {created}",
            "",
            "## Task",
            task,
            "",
            "## User requirements (verbatim, unmodified)",
        ]
        for name, value in user_inputs.items():
            if value is None or not str(value).strip():
                continue
            parts += [f"### {name}", "```text", str(value).rstrip(), "```", ""]

        parts += ["## Relevant metadata"]
        if meta_text:
            parts += ["```json", meta_text, "```"]
        else:
            parts += ["None supplied. State any assumptions you make about schemas or data."]

        parts += [
            "",
            "## Response contract",
            f"Start with the line `{HANDOFF_ID_LABEL} {hid}`.",
            "Use these headings in order: " + ", ".join(f"`## {s}`" for s in RESPONSE_SECTIONS) + ".",
            f"End with the line `{END_MARKER}`.",
        ]
        return BuiltPrompt(hid, module_key, "\n".join(parts) + "\n", created)
