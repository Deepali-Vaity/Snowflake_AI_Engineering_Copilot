import pytest

from config.settings import PROJECT_ROOT
from copilot.services.artifact_service import (
    ST_PROMPT, ST_SAVED, ST_VALIDATED, ArtifactError, ArtifactService,
)
from copilot.services.prompt_builder import PromptBuilder
from copilot.services.prompt_service import PromptService
from copilot.services.response_validator import LABEL, ResponseValidator

REQ_TEXT = "UNIQUE-REQUIREMENT-TEXT-12345"


def make_builder():
    return PromptBuilder(PromptService(PROJECT_ROOT / "prompts"))


@pytest.fixture
def env(tmp_path):
    p = make_builder().build("SQL_GENERATION", {"requirement": REQ_TEXT})
    return ArtifactService(tmp_path / "handoffs"), p, ResponseValidator()


def good(p, extra=""):
    return (f"HANDOFF-ID: {p.handoff_id}\n\n## Summary\ns\n\n## Result\n```sql\nselect 1\n```\n{extra}\n"
            "## Assumptions\na\n\n## Risks and Validation\nr\n\n<<END-OF-RESPONSE>>\n")


def test_register_writes_metadata_only_manifest(env):
    art, p, _ = env
    m = art.register(p)
    assert m["status"] == ST_PROMPT and m["workflow"] == "SQL_GENERATION" and m["label"] == LABEL
    on_disk = (art.root / p.handoff_id / "manifest.json").read_text(encoding="utf-8")
    assert REQ_TEXT not in on_disk and "Persona" not in on_disk          # no requirement or prompt text
    assert m["prompt_sha256"] == p.sha256 and m["origin_confirmed"] is False
    assert not (art.root / p.handoff_id / "prompt.md").exists()          # nothing stored until Save


def test_validation_updates_history_without_response_text(env):
    art, p, v = env
    art.register(p)
    rep = v.validate(p, good(p, "UNIQUE-RESPONSE-TEXT-999"), origin_confirmed=True)
    m = art.record_validation(rep)
    assert m["status"] == ST_VALIDATED and m["validation_status"] == "VALID" and m["sql_blocks"] == 1
    assert "UNIQUE-RESPONSE-TEXT-999" not in (art.root / p.handoff_id / "manifest.json").read_text(encoding="utf-8")


def test_save_result_writes_prompt_response_sql_and_manifest(env):
    art, p, v = env
    art.register(p)
    text = good(p)
    rep = v.validate(p, text, origin_confirmed=True)
    saved = art.save_result(p, text, rep)
    d = art.root / p.handoff_id
    assert set(saved.files) == {"prompt.md", "response.md", "sql/block_01.sql", "manifest.json"}
    assert (d / "response.md").read_text(encoding="utf-8") == text            # exactly what was pasted
    assert (d / "prompt.md").read_text(encoding="utf-8") == p.text
    sql = (d / "sql" / "block_01.sql").read_text(encoding="utf-8")
    assert "MANUALLY PROVIDED CLAUDE RESPONSE" in sql and "NOT EXECUTED" in sql
    assert sql.rstrip().endswith("select 1")
    m = art.load_manifest(p.handoff_id)
    assert m["status"] == ST_SAVED and m["saved_at"] and m["saved_with_validation_errors"] is False
    assert not list(d.rglob("*.tmp"))                                           # atomic writes leave no temp files


def test_save_refused_when_response_has_errors_unless_explicitly_accepted(env):
    art, p, v = env
    art.register(p)
    rep = v.validate(p, "just some text", origin_confirmed=True)
    with pytest.raises(ArtifactError, match="errors"):
        art.save_result(p, "just some text", rep)
    saved = art.save_result(p, "just some text", rep, accepted_with_errors=True)
    assert art.load_manifest(p.handoff_id)["saved_with_validation_errors"] is True and saved.files


def test_responses_with_credentials_are_never_saved_even_if_accepted(env):
    art, p, v = env
    art.register(p)
    text = good(p, "password=Hunter2!")
    rep = v.validate(p, text, origin_confirmed=True)
    with pytest.raises(ArtifactError, match="credential"):
        art.save_result(p, text, rep, accepted_with_errors=True)
    assert not (art.root / p.handoff_id / "response.md").exists()


def test_report_for_another_handoff_is_rejected(env):
    art, p, v = env
    other = make_builder().build("SQL_GENERATION", {"requirement": "y"})
    art.register(p)
    rep = v.validate(other, good(other), origin_confirmed=True)
    with pytest.raises(ArtifactError, match="different handoffs"):
        art.save_result(p, good(other), rep)


@pytest.mark.parametrize("bad_id", ["../evil", "hand-../../x", "hand-ZZZZZZZZZZZZ", "", "hand-123", "C:\\x"])
def test_handoff_ids_cannot_escape_the_artifact_folder(env, bad_id):
    art, _, _ = env
    with pytest.raises(ArtifactError):
        art.manifest_path(bad_id)


def test_history_is_newest_first_and_skips_junk(env):
    art, _, _ = env
    b = make_builder()
    a = b.build("SQL_GENERATION", {"requirement": "a"}, handoff_id="hand-aaaaaaaaaaaa")
    c = b.build("LOG_ANALYSIS", {"requirement": "b", "log_text": "x"}, handoff_id="hand-bbbbbbbbbbbb")
    art.register(a)
    art.register(c)
    art.update("hand-aaaaaaaaaaaa", created_at="2026-01-01T00:00:00+00:00")
    art.update("hand-bbbbbbbbbbbb", created_at="2026-02-01T00:00:00+00:00")
    (art.root / "not-a-handoff").mkdir()
    (art.root / "hand-cccccccccccc").mkdir()                                    # folder without manifest
    (art.root / "hand-dddddddddddd").mkdir()
    (art.root / "hand-dddddddddddd" / "manifest.json").write_text("{broken", encoding="utf-8")
    assert [m["handoff_id"] for m in art.list_history()] == ["hand-bbbbbbbbbbbb", "hand-aaaaaaaaaaaa"]
    assert art.list_history(limit=1)[0]["workflow"] == "LOG_ANALYSIS"


def test_empty_history(tmp_path):
    assert ArtifactService(tmp_path / "nope").list_history() == []
