import pytest

from config.settings import PROJECT_ROOT
from copilot.services.prompt_service import (
    END_MARKER, RESPONSE_SECTIONS, TASKS, PromptError, PromptService, SensitiveContentError,
)


@pytest.fixture
def svc():
    return PromptService(PROJECT_ROOT / "prompts")


def test_prompt_contains_requirements_metadata_and_contract(svc):
    p = svc.build_prompt("sql_developer", {"Requirements": "Monthly revenue by region"},
                         {"tables": ["SALES.ORDERS(order_id, amount)"]}, handoff_id="hand-test1")
    assert "HANDOFF-ID: hand-test1" in p.text
    assert "Monthly revenue by region" in p.text
    assert "SALES.ORDERS(order_id, amount)" in p.text
    assert "Snowflake" in p.text
    assert END_MARKER in p.text
    for section in RESPONSE_SECTIONS:
        assert f"## {section}" in p.text
    assert p.module_key == "sql_developer"


def test_user_input_preserved_verbatim(svc):
    text = "Line 1\n  indented   spaces\n'quotes' and \"double\" <tags> & $pecial"
    p = svc.build_prompt("sql_optimizer", {"Requirements": text})
    assert text in p.text


def test_no_metadata_states_so_honestly(svc):
    p = svc.build_prompt("sql_developer", {"Requirements": "x"})
    assert "None supplied" in p.text


def test_generated_handoff_id_is_unique(svc):
    a = svc.build_prompt("sql_developer", {"Requirements": "x"})
    b = svc.build_prompt("sql_developer", {"Requirements": "x"})
    assert a.handoff_id != b.handoff_id


@pytest.mark.parametrize("key", list(TASKS))
def test_every_module_has_a_prompt(svc, key):
    p = svc.build_prompt(key, {"Requirements": "do the thing"})
    assert TASKS[key][0] in p.text


def test_unknown_module_rejected(svc):
    with pytest.raises(PromptError):
        svc.build_prompt("nope", {"Requirements": "x"})


@pytest.mark.parametrize("inputs", [{}, {"Requirements": ""}, {"Requirements": "   \n"}, None])
def test_empty_requirements_rejected(svc, inputs):
    with pytest.raises(PromptError):
        svc.build_prompt("sql_developer", inputs)


@pytest.mark.parametrize("secret_text", [
    "connect with password=Hunter2!",
    "api_key: abcdef123456",
    "-----BEGIN PRIVATE KEY-----\nabc",
    "Authorization: Bearer abcdefghijklmnopqrstuvwxyz123456",
])
def test_credentials_in_inputs_blocked(svc, secret_text):
    with pytest.raises(SensitiveContentError) as ei:
        svc.build_prompt("sql_developer", {"Requirements": secret_text})
    assert "Hunter2" not in str(ei.value)  # never echo the secret


def test_credentials_in_metadata_blocked(svc):
    with pytest.raises(SensitiveContentError):
        svc.build_prompt("sql_developer", {"Requirements": "ok"}, {"conn": "pwd=abc123"})


def test_missing_system_instructions_raises(tmp_path):
    with pytest.raises(PromptError):
        PromptService(tmp_path).build_prompt("sql_developer", {"Requirements": "x"})
