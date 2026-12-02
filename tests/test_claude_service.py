import pytest

from config.settings import PROJECT_ROOT
from copilot.services.claude_service import (
    STATUS_MALFORMED, STATUS_MISSING, STATUS_VALID, ClaudeService,
)
from copilot.services.prompt_service import PromptError, PromptService


@pytest.fixture
def claude():
    return ClaudeService(PromptService(PROJECT_ROOT / "prompts"))


def good_response(hid):
    return (f"HANDOFF-ID: {hid}\n\n## Summary\nok\n\n## Result\n```sql\nselect 1\n```\n\n"
            "## Assumptions\nnone\n\n## Risks and Validation\nlow\n\n<<END-OF-RESPONSE>>\n")


def test_handoff_preserves_original_inputs(claude):
    inputs = {"Requirements": "  keep   exact\nwhitespace  "}
    req = claude.create_handoff("sql_developer", inputs, {"t": ["a"]})
    inputs["Requirements"] = "mutated afterwards"
    assert req.original_inputs["Requirements"] == "  keep   exact\nwhitespace  "
    with pytest.raises(TypeError):
        req.original_inputs["Requirements"] = "x"  # read-only
    assert req.handoff_id in req.prompt


def test_handoff_rejects_empty_requirements(claude):
    with pytest.raises(PromptError):
        claude.create_handoff("sql_developer", {"Requirements": " "})


@pytest.mark.parametrize("pasted", [None, "", "   \n"])
def test_missing_response_detected_and_nothing_fabricated(claude, pasted):
    req = claude.create_handoff("sql_developer", {"Requirements": "x"})
    resp = claude.accept_response(req, pasted)
    assert resp.status == STATUS_MISSING
    assert resp.sql_blocks == ()
    assert resp.raw_text in ("", "   \n")  # nothing was generated


def test_valid_response_accepted_and_sql_extracted(claude):
    req = claude.create_handoff("sql_developer", {"Requirements": "x"})
    text = good_response(req.handoff_id)
    resp = claude.accept_response(req, text)
    assert resp.status == STATUS_VALID and resp.is_valid
    assert resp.raw_text == text  # byte-for-byte
    assert resp.sql_blocks == ("select 1",)


def test_wrong_handoff_id_malformed(claude):
    req = claude.create_handoff("sql_developer", {"Requirements": "x"})
    resp = claude.accept_response(req, good_response("hand-OTHER"))
    assert resp.status == STATUS_MALFORMED
    assert any("different handoff id" in i for i in resp.issues)


def test_truncated_response_malformed(claude):
    req = claude.create_handoff("sql_developer", {"Requirements": "x"})
    text = good_response(req.handoff_id).replace("<<END-OF-RESPONSE>>", "")
    text = text[: text.index("## Assumptions")] + "```sql\nselect"
    resp = claude.accept_response(req, text)
    assert resp.status == STATUS_MALFORMED
    joined = " ".join(resp.issues)
    assert "Assumptions" in joined and "end marker" in joined and "code fence" in joined


def test_free_text_reply_malformed(claude):
    req = claude.create_handoff("sql_developer", {"Requirements": "x"})
    resp = claude.accept_response(req, "Sure! Here is some SQL: select 1")
    assert resp.status == STATUS_MALFORMED
    assert len(resp.issues) >= 4


def test_service_is_manual_only(claude):
    assert claude.mode == "MANUAL HANDOFF"
