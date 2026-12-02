"""Single place where every shared service is built (used by the Streamlit app and by the tests).

One Settings object, one SnowflakeService (one connection policy), one SQL validator, one AuditService, one PromptService and one
HandoffCenterService are shared by all modules. Tests pass a SnowflakeService built with a fake ``connect_fn``.
"""
from __future__ import annotations

from copilot.modules.orchestrator import Orchestrator as ModuleRegistry
from copilot.services.artifact_service import ArtifactService
from copilot.services.audit_service import AuditService
from copilot.services.dq_engine import DqEngine, DqStore
from copilot.services.dq_service import DqRcaService
from copilot.services.etl_documentation_service import EtlDocumentationService
from copilot.services.file_service import FileService
from copilot.services.handoff_service import HandoffCenterService
from copilot.services.log_analyzer import LogAnalyzerService
from copilot.services.metadata_service import MetadataService
from copilot.services.migration_engine import MigrationService
from copilot.services.prompt_builder import PromptBuilder
from copilot.services.prompt_service import PromptService
from copilot.services.query_history_service import QueryHistoryService
from copilot.services.response_validator import ResponseValidator
from copilot.services.snowflake_artifact_store import SnowflakeArtifactStore
from copilot.services.snowflake_service import SnowflakeService
from copilot.services.sql_developer_service import SqlDeveloperService
from copilot.services.sql_optimizer_service import SqlOptimizerService
from copilot.services.sql_review_service import SqlReviewService
from copilot.services.sql_validator import SqlValidator
from copilot.services.testgen_engine import TestGenService
from copilot.services.workflow_engine import Orchestrator, WorkflowStore
from copilot.services.workflow_tools import build_registry


def build_services(settings, snowflake: SnowflakeService | None = None) -> dict:
    prompts = PromptService(settings.prompts_dir)
    audit = AuditService(settings.audit_dir)
    artifacts = ArtifactService(settings.outputs_dir / "handoffs")
    snowflake = snowflake or SnowflakeService(settings)
    metadata = MetadataService(snowflake)
    handoff = HandoffCenterService(PromptBuilder(prompts), ResponseValidator(), artifacts, audit,
                                   remote_store=SnowflakeArtifactStore(snowflake, settings.snowflake.database))
    sqldev = SqlDeveloperService(metadata, snowflake, handoff, audit)
    sqlreview = SqlReviewService(sqldev, handoff, audit)
    svc = {
        "settings": settings, "prompts": prompts, "snowflake": snowflake, "validator": SqlValidator(), "audit": audit,
        "files": FileService(settings.max_upload_mb, settings.outputs_dir), "orchestrator": ModuleRegistry(), "metadata": metadata,
        "artifacts": artifacts, "handoff": handoff, "sqldev": sqldev, "sqlreview": sqlreview,
        "etl": EtlDocumentationService(sqldev, handoff, audit),
        "sqloptimizer": SqlOptimizerService(sqlreview, QueryHistoryService(snowflake), sqldev, handoff, audit),
        "dq": DqRcaService(DqEngine(snowflake, audit, DqStore(settings.outputs_dir)), metadata, handoff, audit),
        "migration": MigrationService(handoff, audit), "loganalyzer": LogAnalyzerService(handoff, audit), "testgen": TestGenService(handoff, audit),
    }
    svc["workflows"] = Orchestrator(svc, audit, build_registry(), WorkflowStore(settings.outputs_dir))
    return svc
