from pathlib import Path

from config.settings import (
    AI_MODE, DEFAULT_MAX_ROWS, DEFAULT_TIMEOUT_SECONDS, HARD_MAX_ROWS, load_settings,
)


def load(env):
    return load_settings(env=env, load_dotenv_file=False)


def test_defaults_with_empty_env():
    s = load({})
    assert s.query_timeout_seconds == DEFAULT_TIMEOUT_SECONDS
    assert s.max_result_rows == DEFAULT_MAX_ROWS
    assert s.ai_mode == AI_MODE == "MANUAL HANDOFF"
    assert not s.snowflake.is_configured
    assert s.audit_dir.is_absolute()


def test_missing_fields_reported():
    s = load({"SNOWFLAKE_ACCOUNT": "acme"})
    assert not s.snowflake.is_configured
    assert s.snowflake.missing_fields() == ["SNOWFLAKE_USER", "SNOWFLAKE_PASSWORD"]


def test_password_auth_configured():
    s = load({"SNOWFLAKE_ACCOUNT": "a", "SNOWFLAKE_USER": "u", "SNOWFLAKE_PASSWORD": "p"})
    assert s.snowflake.is_configured


def test_external_authenticator_needs_no_password():
    s = load({"SNOWFLAKE_ACCOUNT": "a", "SNOWFLAKE_USER": "u",
              "SNOWFLAKE_AUTHENTICATOR": "externalbrowser"})
    assert s.snowflake.is_configured


def test_connection_name_is_sufficient():
    s = load({"SNOWFLAKE_CONNECTION_NAME": "default"})
    assert s.snowflake.is_configured
    assert s.snowflake.missing_fields() == []


def test_password_never_in_repr_or_safe_dict():
    secret = "S3cr3t-Value-123"
    s = load({"SNOWFLAKE_ACCOUNT": "a", "SNOWFLAKE_USER": "u", "SNOWFLAKE_PASSWORD": secret})
    assert secret not in repr(s)
    assert secret not in repr(s.snowflake)
    assert secret not in str(s.safe_dict())
    assert s.safe_dict()["snowflake.password"] == "<set>"


def test_numeric_overrides_and_clamping():
    s = load({"COPILOT_QUERY_TIMEOUT_SECONDS": "30", "COPILOT_MAX_RESULT_ROWS": "5000000"})
    assert s.query_timeout_seconds == 30
    assert s.max_result_rows == HARD_MAX_ROWS


def test_invalid_numbers_fall_back_to_defaults():
    s = load({"COPILOT_QUERY_TIMEOUT_SECONDS": "abc", "COPILOT_MAX_RESULT_ROWS": "-5"})
    assert s.query_timeout_seconds == DEFAULT_TIMEOUT_SECONDS
    assert s.max_result_rows == 1  # clamped to lower bound


def test_relative_audit_dir_resolved_against_project_root():
    s = load({"COPILOT_AUDIT_DIR": "somewhere/audit"})
    assert s.audit_dir.is_absolute()
    assert s.audit_dir.name == "audit"


def test_stale_environment_variables_that_override_dotenv_are_detected_by_name_only(tmp_path):
    from config.settings import conflict_help, env_conflicts
    dotenv = tmp_path / ".env"
    dotenv.write_text("SNOWFLAKE_ACCOUNT=ORG-GOOD\nSNOWFLAKE_USER=same\nSNOWFLAKE_PASSWORD=new-secret-value\n"
                      "SNOWFLAKE_ROLE=\nOTHER_THING=x\nCOPILOT_MAX_RESULT_ROWS=500\n", encoding="utf-8")
    env = {"SNOWFLAKE_ACCOUNT": "OLD-WRONG",            # differs  -> conflict
           "SNOWFLAKE_USER": "same",                    # same     -> fine
           "SNOWFLAKE_PASSWORD": "old-secret-value",    # differs  -> conflict
           "SNOWFLAKE_ROLE": "",                        # both blank -> fine
           "OTHER_THING": "y",                          # not a project variable -> ignored
           "COPILOT_MAX_RESULT_ROWS": "9"}              # differs  -> conflict
    found = env_conflicts(env, dotenv)
    assert found == ["COPILOT_MAX_RESULT_ROWS", "SNOWFLAKE_ACCOUNT", "SNOWFLAKE_PASSWORD"]
    text = conflict_help(found)
    for secret in ("OLD-WRONG", "ORG-GOOD", "old-secret-value", "new-secret-value"):
        assert secret not in text and secret not in repr(found)          # names only, never values
    assert "Remove-Item Env:SNOWFLAKE_*" in text


def test_no_conflicts_when_environment_matches_or_is_empty(tmp_path):
    from config.settings import env_conflicts
    dotenv = tmp_path / ".env"
    dotenv.write_text("SNOWFLAKE_ACCOUNT=ORG-GOOD\n", encoding="utf-8")
    assert env_conflicts({}, dotenv) == []
    assert env_conflicts({"SNOWFLAKE_ACCOUNT": "ORG-GOOD"}, dotenv) == []
    assert env_conflicts({"SNOWFLAKE_ACCOUNT": "x"}, tmp_path / "missing.env") == []   # no .env file at all


def test_outputs_dir_default_relative_and_absolute(tmp_path):
    assert load({}).outputs_dir.name == "outputs" and load({}).outputs_dir.is_absolute()
    assert load({"COPILOT_OUTPUTS_DIR": "elsewhere/out"}).outputs_dir.is_absolute()
    assert Path(load({"COPILOT_OUTPUTS_DIR": str(tmp_path)}).outputs_dir) == tmp_path


def test_absolute_audit_dir_preserved(tmp_path):
    s = load({"COPILOT_AUDIT_DIR": str(tmp_path)})
    assert Path(s.audit_dir) == tmp_path
