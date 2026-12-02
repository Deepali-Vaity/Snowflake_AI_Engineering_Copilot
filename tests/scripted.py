"""Shared helpers for the phase 7-13 tests: a scripted fake Snowflake and a service factory. No network, no credentials."""
import dataclasses

from config.settings import load_settings
from copilot.bootstrap import build_services
from copilot.services.snowflake_service import SnowflakeService
from tests.fake_snowflake import FakeConn, FakeCursor
from tests.structures import all_structures

ENV = {"SNOWFLAKE_ACCOUNT": "a", "SNOWFLAKE_USER": "u", "SNOWFLAKE_PASSWORD": "pw", "SNOWFLAKE_ROLE": "R",
       "SNOWFLAKE_DATABASE": "COPILOT_SAMPLE_DB", "SNOWFLAKE_SCHEMA": "RAW"}
DB = "COPILOT_SAMPLE_DB"


class ScriptedCursor(FakeCursor):
    """Answers from ``conn.results`` (first matching needle) BEFORE the generic fake branches, so generated DQ SQL gets scripted counts."""

    def execute(self, sql, params=None, timeout=None):
        c, up = self.conn, sql.upper()
        if not up.startswith("USE SECONDARY ROLES"):
            for needle, (cols, rows) in c.results.items():
                if needle.upper() in up:
                    c.log.append((sql, params))
                    self.description, self._rows, self.sfqid = tuple((n,) for n in cols), list(rows), c.next_qid(sql)
                    return
        super().execute(sql, params, timeout)


class ScriptedConn(FakeConn):
    def cursor(self):
        return ScriptedCursor(self)


def make_services(tmp_path, structures=None, results=None, env=None, **kw):
    """-> (svc dict built by the real bootstrap, conn). Output and audit folders live in tmp_path."""
    conn = ScriptedConn(structures if structures is not None else all_structures(), results=results or {}, **kw)
    settings = dataclasses.replace(load_settings(env=env or ENV, load_dotenv_file=False), outputs_dir=tmp_path / "out", audit_dir=tmp_path / "audit")
    sf = SnowflakeService(settings, connect_fn=lambda **k: conn)
    return build_services(settings, sf), conn
