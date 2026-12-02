"""Shared module descriptor. Phase 1 modules are descriptors only (no AI logic)."""
from __future__ import annotations

from dataclasses import dataclass

STATUS_PLANNED = "Planned"
STATUS_FOUNDATION = "Foundation (Phase 1)"
STATUS_IMPLEMENTED = "Implemented"


@dataclass(frozen=True)
class ModuleInfo:
    key: str            # matches prompt_service.TASKS and audit "module"
    title: str          # sidebar / page title
    description: str
    status: str
    implemented_phase1: str
    planned_later: str
    uses_snowflake: bool = False

    @property
    def is_functional(self) -> bool:
        """True only when the module does real work beyond the shared handoff."""
        return False
