"""Module execution layer: registry and lookup of copilot modules.

Phase 1 scope: the orchestrator only registers and describes modules. It does not
plan, chain or execute work, and it never calls an AI.
"""
from __future__ import annotations

from copilot.modules import (
    data_quality, etl_documentation, log_analyzer, migration,
    sql_developer, sql_optimizer, test_generator,
)
from copilot.modules.base import STATUS_FOUNDATION, STATUS_IMPLEMENTED, ModuleInfo

INFO = ModuleInfo(
    key="orchestrator",
    title="Agent Orchestrator",
    description="Plan multi-step work across modules. Phase 1 provides the module registry only.",
    status=STATUS_FOUNDATION,
    implemented_phase1="Workflow registry, classifier, state tracking, approvals, retries, history and the end-to-end SQL development workflow.",
    planned_later="Scheduling, resumable workflows.",
    uses_snowflake=False,
)

_ALL = (
    sql_developer.INFO, sql_optimizer.INFO, etl_documentation.INFO, data_quality.INFO,
    migration.INFO, log_analyzer.INFO, test_generator.INFO, INFO,
)


class Orchestrator:
    def __init__(self, modules=_ALL):
        self._modules = {m.key: m for m in modules}
        if len(self._modules) != len(modules):
            raise ValueError("Duplicate module keys in registry")

    def list_modules(self) -> list:
        return list(self._modules.values())

    def get(self, key: str) -> ModuleInfo:
        try:
            return self._modules[key]
        except KeyError:
            raise KeyError(f"Unknown module: {key!r}") from None

    def status_summary(self) -> dict:
        summary = {}
        for m in self._modules.values():
            summary[m.status] = summary.get(m.status, 0) + 1
        return summary
