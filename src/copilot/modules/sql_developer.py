"""SQL Developer module (Phase 4: implemented; UI in copilot/ui/sql_developer.py)."""
from __future__ import annotations

from copilot.modules.base import STATUS_IMPLEMENTED, ModuleInfo

INFO = ModuleInfo(
    key="sql_developer",
    title="SQL Developer",
    description="Retrieve and compare source and target structures, build a Claude prompt, analyse the SQL that "
                "comes back, and run approved read-only SELECTs.",
    status=STATUS_IMPLEMENTED,
    implemented_phase1="Structure retrieval and comparison, prompt generation, SQL parsing and structural "
                       "analysis, EXPLAIN compile check, guarded SELECT execution, download, history.",
    planned_later="Snowflake-side semantic validation against sample data, saved prompt presets.",
    uses_snowflake=True,
)
