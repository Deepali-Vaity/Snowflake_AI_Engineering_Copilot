"""Central configuration. Values come from environment variables / .env only.

The password is held in a field excluded from repr and is never emitted by
``Settings.safe_dict``.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

try:  # optional at import time so tests stay hermetic
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover
    load_dotenv = None

PROJECT_ROOT = Path(__file__).resolve().parent.parent

APP_NAME = "Snowflake AI Engineering Copilot"
APP_VERSION = "0.1.0-phase1"
AI_MODE = "MANUAL HANDOFF"
AI_MODE_DESCRIPTION = (
    "Prompts are generated here and pasted into Claude Enterprise by the user. "
    "Responses are pasted back manually. No AI API is called."
)

DEFAULT_TIMEOUT_SECONDS = 60
DEFAULT_MAX_ROWS = 1000
HARD_MAX_ROWS = 100_000
HARD_MAX_TIMEOUT_SECONDS = 3600


def _int_env(env, name: str, default: int, lo: int, hi: int) -> int:
    raw = (env.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return max(lo, min(hi, value))


@dataclass(frozen=True)
class SnowflakeSettings:
    connection_name: str = ""
    account: str = ""
    user: str = ""
    password: str = field(default="", repr=False)
    authenticator: str = "snowflake"
    role: str = ""
    warehouse: str = ""
    database: str = ""
    schema: str = ""

    @property
    def is_configured(self) -> bool:
        if self.connection_name:
            return True
        if not (self.account and self.user):
            return False
        if self.authenticator.lower() == "snowflake":
            return bool(self.password)
        return True

    def missing_fields(self) -> list[str]:
        if self.connection_name:
            return []
        missing = []
        if not self.account:
            missing.append("SNOWFLAKE_ACCOUNT")
        if not self.user:
            missing.append("SNOWFLAKE_USER")
        if self.authenticator.lower() == "snowflake" and not self.password:
            missing.append("SNOWFLAKE_PASSWORD")
        return missing


@dataclass(frozen=True)
class Settings:
    snowflake: SnowflakeSettings
    query_timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS
    max_result_rows: int = DEFAULT_MAX_ROWS
    login_timeout_seconds: int = 20
    audit_dir: Path = PROJECT_ROOT / "data" / "audit"
    outputs_dir: Path = PROJECT_ROOT / "outputs"
    save_to_snowflake: bool = True      # default state of the "also save to Snowflake" checkbox
    max_upload_mb: int = 5
    log_level: str = "INFO"
    prompts_dir: Path = PROJECT_ROOT / "prompts"
    ai_mode: str = AI_MODE

    def safe_dict(self) -> dict:
        """Settings suitable for display. Never contains the password."""
        sf = self.snowflake
        if sf.connection_name:
            source = f"connections.toml:{sf.connection_name}"
        else:
            source = "environment" if sf.is_configured else "not configured"
        return {
            "snowflake.auth_source": source,
            "snowflake.account": sf.account or "-",
            "snowflake.user": sf.user or "-",
            "snowflake.authenticator": sf.authenticator,
            "snowflake.password": "<set>" if sf.password else "<not set>",
            "snowflake.role": sf.role or "-",
            "snowflake.warehouse": sf.warehouse or "-",
            "snowflake.database": sf.database or "-",
            "snowflake.schema": sf.schema or "-",
            "query_timeout_seconds": self.query_timeout_seconds,
            "max_result_rows": self.max_result_rows,
            "login_timeout_seconds": self.login_timeout_seconds,
            "audit_dir": str(self.audit_dir),
            "outputs_dir": str(self.outputs_dir),
            "save_to_snowflake_default": self.save_to_snowflake,
            "max_upload_mb": self.max_upload_mb,
            "ai_mode": self.ai_mode,
        }


def env_conflicts(env=None, dotenv_path=None) -> list:
    """Names (never values) of SNOWFLAKE_*/COPILOT_* variables present in the process environment with a
    DIFFERENT value than in .env. The environment wins over .env, so a stale variable (for example one injected
    into a terminal when it was opened) silently overrides a corrected .env."""
    try:
        from dotenv import dotenv_values
    except ImportError:  # pragma: no cover
        return []
    env = os.environ if env is None else env
    file_values = dotenv_values(dotenv_path or PROJECT_ROOT / ".env")
    return sorted(k for k, v in file_values.items()
                  if k.startswith(("SNOWFLAKE_", "COPILOT_")) and k in env and (env.get(k) or "") != (v or ""))


def conflict_help(names) -> str:
    """User-facing explanation. Lists variable NAMES only."""
    return ("These variables are set in the environment of the terminal that started the app and differ from your "
            f".env, so the environment value is used and your .env edit is ignored: {', '.join(names)}. "
            "Clear them and restart the app. PowerShell: Remove-Item Env:SNOWFLAKE_* ; then run "
            "streamlit run app.py again (or open a new terminal).")


def load_settings(env=None, load_dotenv_file: bool = True) -> Settings:
    """Build Settings from ``env`` (defaults to os.environ after loading .env)."""
    if env is None:
        if load_dotenv_file and load_dotenv is not None and os.environ.get("COPILOT_DISABLE_DOTENV") != "1":
            load_dotenv(PROJECT_ROOT / ".env", override=False)
        env = os.environ

    def g(name: str, default: str = "") -> str:
        return (env.get(name) or default).strip()

    sf = SnowflakeSettings(
        connection_name=g("SNOWFLAKE_CONNECTION_NAME"),
        account=g("SNOWFLAKE_ACCOUNT"),
        user=g("SNOWFLAKE_USER"),
        password=env.get("SNOWFLAKE_PASSWORD") or "",
        authenticator=g("SNOWFLAKE_AUTHENTICATOR", "snowflake"),
        role=g("SNOWFLAKE_ROLE"),
        warehouse=g("SNOWFLAKE_WAREHOUSE"),
        database=g("SNOWFLAKE_DATABASE"),
        schema=g("SNOWFLAKE_SCHEMA"),
    )
    audit_dir = Path(g("COPILOT_AUDIT_DIR", "data/audit"))
    if not audit_dir.is_absolute():
        audit_dir = PROJECT_ROOT / audit_dir

    outputs_dir = Path(g("COPILOT_OUTPUTS_DIR", "outputs"))
    if not outputs_dir.is_absolute():
        outputs_dir = PROJECT_ROOT / outputs_dir

    return Settings(
        snowflake=sf,
        outputs_dir=outputs_dir,
        save_to_snowflake=g("COPILOT_SAVE_TO_SNOWFLAKE", "true").lower() not in ("0", "false", "no", "off"),
        query_timeout_seconds=_int_env(env, "COPILOT_QUERY_TIMEOUT_SECONDS",
                                       DEFAULT_TIMEOUT_SECONDS, 1, HARD_MAX_TIMEOUT_SECONDS),
        max_result_rows=_int_env(env, "COPILOT_MAX_RESULT_ROWS",
                                 DEFAULT_MAX_ROWS, 1, HARD_MAX_ROWS),
        login_timeout_seconds=_int_env(env, "COPILOT_LOGIN_TIMEOUT_SECONDS", 20, 1, 300),
        audit_dir=audit_dir,
        max_upload_mb=_int_env(env, "COPILOT_MAX_UPLOAD_MB", 5, 1, 100),
        log_level=g("COPILOT_LOG_LEVEL", "INFO").upper(),
    )
