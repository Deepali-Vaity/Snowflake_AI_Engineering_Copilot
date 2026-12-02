"""Log Analyzer module (Phase 1: descriptor only)."""
from __future__ import annotations

from copilot.modules.base import STATUS_IMPLEMENTED, ModuleInfo

INFO = ModuleInfo(
    key="log_analyzer",
    title="Log Analyzer",
    description="Analyse pipeline and query logs to find errors, causes and next steps.",
    status=STATUS_IMPLEMENTED,
    implemented_phase1="TXT/LOG/CSV parsing, ten categories by fixed rules, grouping, timeline, redaction, Markdown RCA and CSV summary, manual handoff.",
    planned_later="More rule packs, live QUERY_HISTORY import.",
    uses_snowflake=False,
)
