"""Test Generator module (Phase 1: descriptor only)."""
from __future__ import annotations

from copilot.modules.base import STATUS_IMPLEMENTED, ModuleInfo

INFO = ModuleInfo(
    key="test_generator",
    title="Test Generator",
    description="Generate test cases and validation SQL for tables and transformations.",
    status=STATUS_IMPLEMENTED,
    implemented_phase1="Deterministic test cases in ten categories, manual Claude cases parser, status marking, CSV/Excel export.",
    planned_later="Executing validation SQL in bulk.",
    uses_snowflake=True,
)
