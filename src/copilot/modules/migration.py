"""SQL Migration module (Phase 1: descriptor only)."""
from __future__ import annotations

from copilot.modules.base import STATUS_IMPLEMENTED, ModuleInfo

INFO = ModuleInfo(
    key="migration",
    title="SQL Migration",
    description="Convert SQL from other dialects to Snowflake and list manual follow-ups.",
    status=STATUS_IMPLEMENTED,
    implemented_phase1="Oracle/T-SQL/MySQL/PostgreSQL to Snowflake with SQLGlot, manual-review warnings, manual Claude handoff, validation and report.",
    planned_later="Stored procedure rewrite assistance, batch conversion.",
    uses_snowflake=False,
)
