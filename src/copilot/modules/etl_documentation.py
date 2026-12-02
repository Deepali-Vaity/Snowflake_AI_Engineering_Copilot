"""ETL Documentation module (Phase 6; UI in copilot/ui/etl_documentation.py, service in services/etl_documentation_service.py)."""
from __future__ import annotations

from copilot.modules.base import STATUS_IMPLEMENTED, ModuleInfo

INFO = ModuleInfo(
    key="etl_documentation",
    title="ETL Documentation",
    description="Parse transformation SQL with SQLGlot, read real source and target metadata, derive an inferred source-to-target "
                "mapping with uncertain mappings marked, and export Markdown, Excel and SQL reference files.",
    status=STATUS_IMPLEMENTED,
    implemented_phase1="SQL lineage and mapping, unmapped and uncertain column detection, 15-section technical document, openpyxl "
                       "mapping workbook, SQL reference file, manual Claude handoff for complex logic with reply validation.",
    planned_later="Multi-statement pipelines, stored procedures, comparison with the GOVERNANCE.SOURCE_TO_TARGET_MAP register.",
    uses_snowflake=True,
)
