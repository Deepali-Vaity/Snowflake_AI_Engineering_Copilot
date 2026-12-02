"""Manual Claude handoff service.

This service NEVER calls an AI. It:
  1. creates a handoff (prompt text + preserved original inputs),
  2. accepts a response that the user pasted back by hand,
  3. reports whether that response is missing, malformed or structurally valid.

It cannot produce AI content; if no response is pasted, there is no result.
"""
from __future__ import annotations

import copy
import re
from dataclasses import dataclass, field
from types import MappingProxyType

from copilot.services.prompt_service import (
    END_MARKER, HANDOFF_ID_LABEL, RESPONSE_SECTIONS, BuiltPrompt, PromptService,
)
from copilot.utils.helpers import utc_now_iso

STATUS_MISSING = "MISSING"
STATUS_MALFORMED = "MALFORMED"
STATUS_VALID = "VALID"

_SQL_FENCE = re.compile(r"```[ \t]*sql[ \t]*\r?\n(.*?)```", re.DOTALL | re.IGNORECASE)
_ID_LINE = re.compile(r"HANDOFF-ID:\s*([A-Za-z0-9_\-]+)")


@dataclass(frozen=True)
class HandoffRequest:
    handoff_id: str
    module_key: str
    prompt: str
    original_inputs: MappingProxyType  # read-only deep copy of what the user typed
    metadata: MappingProxyType
    created_at: str


@dataclass(frozen=True)
class HandoffResponse:
    handoff_id: str
    status: str
    raw_text: str  # exactly what was pasted; never altered
    issues: tuple = field(default_factory=tuple)
    sql_blocks: tuple = field(default_factory=tuple)
    received_at: str = ""

    @property
    def is_valid(self) -> bool:
        return self.status == STATUS_VALID


class ClaudeService:
    """Manual handoff only. Holds no credentials and opens no network connection."""

    mode = "MANUAL HANDOFF"

    def __init__(self, prompt_service: PromptService):
        self._prompts = prompt_service

    def create_handoff(self, module_key: str, user_inputs: dict, metadata=None) -> HandoffRequest:
        inputs = copy.deepcopy(user_inputs)
        meta = copy.deepcopy(metadata) if metadata else {}
        built: BuiltPrompt = self._prompts.build_prompt(module_key, inputs, meta or None)
        return HandoffRequest(
            handoff_id=built.handoff_id,
            module_key=module_key,
            prompt=built.text,
            original_inputs=MappingProxyType(copy.deepcopy(inputs)),
            metadata=MappingProxyType(copy.deepcopy(meta)),
            created_at=built.created_at,
        )

    def accept_response(self, request: HandoffRequest, pasted_text) -> HandoffResponse:
        """Analyse text pasted by the user. The text is stored unmodified."""
        raw = pasted_text if isinstance(pasted_text, str) else ""
        now = utc_now_iso()

        if not raw.strip():
            return HandoffResponse(request.handoff_id, STATUS_MISSING, raw,
                                   ("No response was pasted. Paste Claude's reply to continue.",),
                                   (), now)

        issues = []
        ids = _ID_LINE.findall(raw)
        if not ids:
            issues.append(f"Missing '{HANDOFF_ID_LABEL} {request.handoff_id}' line.")
        elif request.handoff_id not in ids:
            issues.append("Response carries a different handoff id; it belongs to another request.")

        for section in RESPONSE_SECTIONS:
            if not re.search(rf"^\s*##\s+{re.escape(section)}\s*$", raw, re.IGNORECASE | re.MULTILINE):
                issues.append(f"Missing section '## {section}'.")

        if raw.count("```") % 2 != 0:
            issues.append("Unbalanced code fence; the response may be truncated.")

        if END_MARKER not in raw:
            issues.append(f"Missing end marker '{END_MARKER}'; the response may be truncated.")

        sql_blocks = tuple(b.strip() for b in _SQL_FENCE.findall(raw) if b.strip())
        status = STATUS_MALFORMED if issues else STATUS_VALID
        return HandoffResponse(request.handoff_id, status, raw, tuple(issues), sql_blocks, now)
