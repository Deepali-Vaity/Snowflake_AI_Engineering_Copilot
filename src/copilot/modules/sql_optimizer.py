"""SQL Optimizer module (Phase 5; UI in copilot/ui/sql_optimizer.py, service in services/sql_optimizer_service.py)."""
from __future__ import annotations

from copilot.modules.base import STATUS_IMPLEMENTED, ModuleInfo

INFO = ModuleInfo(
    key="sql_optimizer",
    title="SQL Optimizer",
    description="Analyze SQL structure from its syntax tree, collect Snowflake EXPLAIN and query-history evidence, "
                "hand the facts to Claude Enterprise manually, then compare, validate and measure the optimized query.",
    status=STATUS_IMPLEMENTED,
    implemented_phase1="SQLGlot structure analysis (joins, subqueries, aggregates, windows, SELECT *, repeated expressions, "
                       "cartesian joins, missing filters), formatting, EXPLAIN, optimization prompt, reply validation with "
                       "no-fabricated-performance checks, original-vs-optimized comparison, read-only measurement, report.",
    planned_later="Batch optimization, stored procedures, saved baselines.",
    uses_snowflake=True,
)
