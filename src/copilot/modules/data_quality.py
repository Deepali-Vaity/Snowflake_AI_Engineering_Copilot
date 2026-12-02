"""Data Quality & RCA module (Phase 1: descriptor only)."""
from __future__ import annotations

from copilot.modules.base import STATUS_IMPLEMENTED, ModuleInfo

INFO = ModuleInfo(
    key="data_quality",
    title="Data Quality & RCA",
    description="Design data quality checks and structure root-cause analysis for data incidents.",
    status=STATUS_IMPLEMENTED,
    implemented_phase1="Rules (8 types), SELECT-only execution, results storage, sample/evidence collection, deterministic RCA candidates, CSV/Markdown/Excel reports, manual Claude RCA handoff.",
    planned_later="Scheduled runs, thresholds per environment.",
    uses_snowflake=True,
)
