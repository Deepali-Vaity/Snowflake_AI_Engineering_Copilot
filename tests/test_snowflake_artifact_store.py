"""Snowflake copy of saved handoffs: fake connector only, no network."""
import json
import re

import pytest

from config.settings import PROJECT_ROOT, load_settings
from copilot.services.artifact_service import ArtifactService
from copilot.services.audit_service import AuditService, LOG_FILENAME
from copilot.services.handoff_service import HandoffCenterService
from copilot.services.prompt_builder import PromptBuilder
from copilot.services.prompt_service import PromptService
from copilot.services.response_validator import ResponseValidator
from copilot.services.snowflake_artifact_store import SnowflakeArtifactStore
from copilot.services.snowflake_service import SnowflakeService

ENV = {"SNOWFLAKE_ACCOUNT": "a", "SNOWFLAKE_USER": "u", "SNOWFLAKE_PASSWORD": "pw", "SNOWFLAKE_ROLE": "R"}
REQ = "DISTINCTIVE-REQUIREMENT-QQQ"


class Cur:
    def __init__(self, conn): self.conn = conn
    def execute(self, sql, params=None, timeout=None):
        self.conn.log.append((sql, params))
        if self.conn.fail and "MERGE" in sql:
            raise self.conn.fail
    def close(self): pass


class Conn:
    def __init__(self, fail=None): self.log, self.fail, self.closed = [], fail, False
    def cursor(self): return Cur(self)
    def close(self): self.closed = True

    @property
    def executed(self):
        """Statements the store issued, excluding the session-setup USE SECONDARY ROLES NONE."""
        return [e for e in self.log if not e[0].startswith("USE SECONDARY ROLES")]


def build(tmp_path, conn, env=ENV, database="COPILOT_SAMPLE_DB"):
    svc = SnowflakeService(load_settings(env=env, load_dotenv_file=False), connect_fn=lambda **kw: conn)
    store = SnowflakeArtifactStore(svc, database)
    audit = AuditService(tmp_path / "audit")
    hc = HandoffCenterService(PromptBuilder(PromptService(PROJECT_ROOT / "prompts")), ResponseValidator(),
                              ArtifactService(tmp_path / "out"), audit, remote_store=store)
    return hc, store, audit


def reply(p):
    return (f"HANDOFF-ID: {p.handoff_id}\n\n## Summary\ns\n\n## Result\n```sql\nselect 1\n```\n\n"
            "## Assumptions\na\n\n## Risks and Validation\nr\n\n<<END-OF-RESPONSE>>\n")


def flow(hc, also_remote=True, text=None):
    p = hc.create_prompt("SQL_GENERATION", {"requirement": REQ})
    t = text or reply(p)
    rep = hc.submit_and_validate(p, t, True)
    return p, t, hc.save_result(p, t, rep, also_remote=also_remote)


def test_target_name():
    store = SnowflakeArtifactStore(SnowflakeService(load_settings(env=ENV, load_dotenv_file=False),
                                                    connect_fn=lambda **k: None), "copilot_sample_db")
    assert store.target == "COPILOT_SAMPLE_DB.GOVERNANCE.HANDOFF_ARTIFACT"


def test_local_and_snowflake_copies_are_both_saved(tmp_path):
    conn = Conn()
    hc, store, _ = build(tmp_path, conn)
    p, text, saved = flow(hc)
    assert (tmp_path / "out" / p.handoff_id / "response.md").read_text(encoding="utf-8") == text   # local
    assert saved.remote.attempted and saved.remote.ok and saved.remote.target == store.target       # Snowflake
    assert len(conn.executed) == 1 and conn.closed
    assert hc.history()[0]["remote_status"] == "SAVED" and hc.history()[0]["remote_target"] == store.target


def test_only_one_fixed_merge_statement_with_everything_bound(tmp_path):
    conn = Conn()
    hc, _, _ = build(tmp_path, conn)
    p, text, _ = flow(hc)
    sql, params = conn.executed[0]
    assert sql.lstrip().startswith('MERGE INTO "COPILOT_SAMPLE_DB".GOVERNANCE.HANDOFF_ARTIFACT')
    assert sql.count("%s") == len(params) == 14
    for value in (REQ, text, "select 1", p.handoff_id):                      # user content only as parameters
        assert value not in sql
    assert REQ in params[11] and text == params[12] and params[0] == p.handoff_id
    assert json.loads(params[10])[0]["executed"] is False                    # SQL stored as data, never run
    assert not re.search(r"(?i)\b(drop|delete|truncate|grant|create)\b", sql)


def test_write_session_runs_with_the_named_role_only(tmp_path):
    conn = Conn()
    hc, _, _ = build(tmp_path, conn)
    flow(hc)
    assert conn.log[0][0] == "USE SECONDARY ROLES NONE"           # privileges come from SNOWFLAKE_ROLE alone
    assert conn.log[1][0].startswith("MERGE INTO")


def test_snowflake_failure_never_loses_the_local_save(tmp_path):
    class NotFound(Exception):
        errno = 2003
        msg = "SQL compilation error: Object 'X.GOVERNANCE.HANDOFF_ARTIFACT' does not exist or not authorized."

    conn = Conn(fail=NotFound())
    hc, _, audit = build(tmp_path, conn)
    p, text, saved = flow(hc)
    assert (tmp_path / "out" / p.handoff_id / "response.md").exists() and saved.files        # local intact
    r = saved.remote
    assert r.attempted and not r.ok and r.error_category == "not_found"
    assert "does not exist or not authorized" in r.message and "--step 05" in r.message      # exact text + fix
    assert hc.history()[0]["remote_status"] == "FAILED" and hc.history()[0]["remote_error_category"] == "not_found"
    assert conn.closed


def test_remote_copy_only_when_requested(tmp_path):
    conn = Conn()
    hc, _, _ = build(tmp_path, conn)
    _, _, saved = flow(hc, also_remote=False)
    assert saved.remote is None and conn.executed == []
    assert hc.history()[0]["remote_status"] == "NOT_REQUESTED"


def test_saving_again_uses_merge_so_it_updates_not_duplicates(tmp_path):
    conn = Conn()
    hc, _, _ = build(tmp_path, conn)
    p = hc.create_prompt("SQL_GENERATION", {"requirement": REQ})
    rep = hc.submit_and_validate(p, reply(p), True)
    hc.save_result(p, reply(p), rep, also_remote=True)
    hc.save_result(p, reply(p), rep, also_remote=True)
    assert [s.split()[0] for s, _ in conn.executed] == ["MERGE", "MERGE"]
    assert conn.executed[0][1][0] == conn.executed[1][1][0]                  # same key => upsert


def test_audit_records_each_destination_without_content(tmp_path):
    conn = Conn()
    hc, _, audit = build(tmp_path, conn)
    flow(hc)
    ops = [(r.operation_type, r.status) for r in audit.read_all()]
    assert ops[-2:] == [("artifact_generation", "SUCCESS"), ("artifact_snowflake_save", "SUCCESS")]
    raw = (audit.audit_dir / LOG_FILENAME).read_text(encoding="utf-8")
    assert REQ not in raw and "select 1" not in raw and "COPILOT_SAMPLE_DB" not in raw


def test_unconfigured_snowflake_reports_clearly_and_sends_nothing(tmp_path):
    conn = Conn()
    hc, store, _ = build(tmp_path, conn, env={}, database="")
    assert not hc.remote_available
    _, _, saved = flow(hc)
    assert saved.remote.ok is False and saved.remote.error_category == "configuration"
    assert conn.executed == []


def test_secrets_are_still_blocked_before_any_copy(tmp_path):
    conn = Conn()
    hc, _, _ = build(tmp_path, conn)
    p = hc.create_prompt("SQL_GENERATION", {"requirement": REQ})
    bad = reply(p).replace("select 1", "select 1 -- password=Hunter2!")
    rep = hc.submit_and_validate(p, bad, True)
    with pytest.raises(Exception):
        hc.save_result(p, bad, rep, accepted_with_errors=True, also_remote=True)
    assert conn.executed == []


def test_setting_default_and_script_05_registered():
    assert load_settings(env={}, load_dotenv_file=False).save_to_snowflake is True
    assert load_settings(env={"COPILOT_SAVE_TO_SNOWFLAKE": "false"}, load_dotenv_file=False).save_to_snowflake is False
    from copilot.services.sql_script_service import SAMPLE_OBJECTS, SCRIPT_FILES
    assert SCRIPT_FILES["05"] == "05_handoff_artifacts.sql"
    assert ("GOVERNANCE", "HANDOFF_ARTIFACT") not in SAMPLE_OBJECTS          # reset must never drop user data
    assert "HANDOFF_ARTIFACT" not in (PROJECT_ROOT / "sql" / "99_reset_sample_objects.sql").read_text(encoding="utf-8")
