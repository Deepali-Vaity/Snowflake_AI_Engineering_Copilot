"""End-to-end handoff flow with audit; no AI, Snowflake or network involved."""
import inspect
import json

import pytest

from config.settings import PROJECT_ROOT
from copilot.services import artifact_service, handoff_service, prompt_builder
from copilot.services.artifact_service import ArtifactError, ArtifactService
from copilot.services.audit_service import LOG_FILENAME, AuditService
from copilot.services.handoff_service import MODULE, HandoffCenterService
from copilot.services.prompt_builder import PromptBuilder
from copilot.services.prompt_service import PromptError, PromptService, SensitiveContentError
from copilot.services.response_validator import STATUS_INVALID, STATUS_MISSING, ResponseValidator

REQ = "DISTINCTIVE-REQUIREMENT-ABC"
RESP_TEXT = "DISTINCTIVE-RESPONSE-XYZ"


@pytest.fixture
def svc(tmp_path):
    audit = AuditService(tmp_path / "audit")
    arts = ArtifactService(tmp_path / "handoffs")
    return HandoffCenterService(PromptBuilder(PromptService(PROJECT_ROOT / "prompts")),
                                ResponseValidator(), arts, audit), audit, arts


def reply(p, body=RESP_TEXT):
    return (f"HANDOFF-ID: {p.handoff_id}\n\n## Summary\n{body}\n\n## Result\n```sql\nselect 1\n```\n\n"
            "## Assumptions\na\n\n## Risks and Validation\nr\n\n<<END-OF-RESPONSE>>\n")


def ops(audit):
    return [(r.operation_type, r.status, r.error_category) for r in audit.read_all()]


def test_full_flow_audits_each_step(svc):
    s, audit, _ = svc
    p = s.create_prompt("SQL_GENERATION", {"requirement": REQ})
    rep = s.submit_and_validate(p, reply(p), origin_confirmed=True)
    saved = s.save_result(p, reply(p), rep)
    assert rep.status == "VALID" and saved.files
    assert ops(audit) == [("prompt_creation", "SUCCESS", "none"), ("response_submission", "SUCCESS", "none"),
                          ("response_validation", "SUCCESS", "none"), ("artifact_generation", "SUCCESS", "none")]
    assert all(r.module == MODULE for r in audit.read_all())
    assert [m["status"] for m in s.history()] == ["SAVED"]


def test_audit_log_never_contains_requirement_prompt_or_response_text(svc):
    s, audit, _ = svc
    p = s.create_prompt("SQL_GENERATION", {"requirement": REQ})
    rep = s.submit_and_validate(p, reply(p), True)
    s.save_result(p, reply(p), rep)
    raw = (audit.audit_dir / LOG_FILENAME).read_text(encoding="utf-8")
    for leaked in (REQ, RESP_TEXT, "select 1", "Persona", "SQL_GENERATION"):
        assert leaked not in raw
    for line in raw.splitlines():
        assert set(json.loads(line)) == {"operation_id", "module", "timestamp", "operation_type",
                                         "status", "duration_ms", "error_category"}


def test_rejected_prompt_is_audited_and_registers_no_history(svc):
    s, audit, _ = svc
    with pytest.raises(PromptError):
        s.create_prompt("SQL_GENERATION", {"requirement": " "})
    with pytest.raises(SensitiveContentError):
        s.create_prompt("SQL_GENERATION", {"requirement": "password=Hunter2!"})
    assert ops(audit) == [("prompt_creation", "REJECTED", "input")] * 2
    assert s.history() == []
    assert "Hunter2" not in (audit.audit_dir / LOG_FILENAME).read_text(encoding="utf-8")


def test_empty_and_invalid_responses_are_audited_as_failures(svc):
    s, audit, _ = svc
    p = s.create_prompt("SQL_GENERATION", {"requirement": REQ})
    assert s.submit_and_validate(p, "").status == STATUS_MISSING
    assert s.submit_and_validate(p, "free text").status == STATUS_INVALID
    assert ops(audit)[1:] == [("response_submission", "REJECTED", "input"),
                              ("response_validation", "FAILURE", "response_format"),
                              ("response_submission", "SUCCESS", "none"),
                              ("response_validation", "FAILURE", "response_format")]


def test_history_tracks_progress_and_origin(svc):
    s, _, _ = svc
    p = s.create_prompt("SQL_GENERATION", {"requirement": REQ})
    assert s.history()[0]["status"] == "PROMPT_CREATED" and s.history()[0]["origin_confirmed"] is False
    s.submit_and_validate(p, reply(p), origin_confirmed=False)
    h = s.history()[0]
    assert h["status"] == "VALIDATED" and h["validation_status"] == "VALID_WITH_WARNINGS"
    assert h["origin_confirmed"] is False and h["label"] == "MANUALLY PROVIDED CLAUDE RESPONSE"


def test_save_failures_are_audited_without_content(svc):
    s, audit, _ = svc
    p = s.create_prompt("SQL_GENERATION", {"requirement": REQ})
    bad = s.submit_and_validate(p, "free text")
    with pytest.raises(ArtifactError):
        s.save_result(p, "free text", bad)
    assert ops(audit)[-1] == ("artifact_generation", "REJECTED", "validation")


def test_handoff_components_have_no_snowflake_execution_or_network_dependency():
    for mod in (handoff_service, artifact_service, prompt_builder):
        src = inspect.getsource(mod)
        for banned in ("snowflake_service", "execute_select", "connect(", "import requests", "anthropic",
                       "urllib", "http://", "https://"):
            assert banned not in src, (mod.__name__, banned)
