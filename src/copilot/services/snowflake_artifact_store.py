"""Optional copy of saved handoff artifacts into Snowflake: GOVERNANCE.HANDOFF_ARTIFACT.

This is the ONLY place the application writes to Snowflake. It is deliberately narrow:
  * one table (created by sql/05_handoff_artifacts.sql, never by the app),
  * one fixed MERGE statement whose values are all bound parameters (no text is ever interpolated),
  * only invoked after a successful local save and an explicit user choice,
  * never executes any pasted SQL (SQL blocks are stored as data in a VARIANT column).
"""
from __future__ import annotations

import json

from config.settings import APP_VERSION
from copilot.services.artifact_service import RemoteSaveResult
from copilot.services.prompt_builder import HandoffPrompt
from copilot.services.response_validator import ValidationReport
from copilot.services.snowflake_service import SnowflakeService, SnowflakeServiceError, classify_exception
from copilot.utils.validators import quote_identifier

SCHEMA = "GOVERNANCE"
TABLE = "HANDOFF_ARTIFACT"

_MERGE = """MERGE INTO {target} t USING (
  SELECT %s AS HANDOFF_ID, %s AS WORKFLOW, %s AS CREATED_AT, %s AS SAVED_AT, %s AS VALIDATION_STATUS,
         %s AS ORIGIN_CONFIRMED, %s AS SAVED_WITH_ERRORS, %s AS PROMPT_SHA256, %s AS RESPONSE_SHA256,
         PARSE_JSON(%s) AS METADATA_TABLES, PARSE_JSON(%s) AS SQL_BLOCKS, %s AS PROMPT_TEXT,
         %s AS RESPONSE_TEXT, %s AS APP_VERSION
) s ON t.HANDOFF_ID = s.HANDOFF_ID
WHEN MATCHED THEN UPDATE SET
  WORKFLOW = s.WORKFLOW, SAVED_AT = s.SAVED_AT, VALIDATION_STATUS = s.VALIDATION_STATUS,
  ORIGIN_CONFIRMED = s.ORIGIN_CONFIRMED, SAVED_WITH_ERRORS = s.SAVED_WITH_ERRORS,
  PROMPT_SHA256 = s.PROMPT_SHA256, RESPONSE_SHA256 = s.RESPONSE_SHA256, METADATA_TABLES = s.METADATA_TABLES,
  SQL_BLOCKS = s.SQL_BLOCKS, PROMPT_TEXT = s.PROMPT_TEXT, RESPONSE_TEXT = s.RESPONSE_TEXT,
  APP_VERSION = s.APP_VERSION
WHEN NOT MATCHED THEN INSERT
  (HANDOFF_ID, WORKFLOW, CREATED_AT, SAVED_AT, VALIDATION_STATUS, ORIGIN_CONFIRMED, SAVED_WITH_ERRORS,
   PROMPT_SHA256, RESPONSE_SHA256, METADATA_TABLES, SQL_BLOCKS, PROMPT_TEXT, RESPONSE_TEXT, APP_VERSION)
  VALUES (s.HANDOFF_ID, s.WORKFLOW, s.CREATED_AT, s.SAVED_AT, s.VALIDATION_STATUS, s.ORIGIN_CONFIRMED,
          s.SAVED_WITH_ERRORS, s.PROMPT_SHA256, s.RESPONSE_SHA256, s.METADATA_TABLES, s.SQL_BLOCKS,
          s.PROMPT_TEXT, s.RESPONSE_TEXT, s.APP_VERSION)"""

SETUP_HINT = ("Run: python scripts/setup_snowflake.py --step 05 --execute (creates the table in the "
              "configured database).")


def _ts(iso: str) -> str:
    """ISO-8601 with offset -> 'YYYY-MM-DD HH:MM:SS' (UTC wall clock) for a TIMESTAMP_NTZ column."""
    return iso.replace("T", " ")[:19]


class SnowflakeArtifactStore:
    def __init__(self, service: SnowflakeService, database: str):
        self._sf = service
        self._database = database
        self.target = f"{database.upper()}.{SCHEMA}.{TABLE}" if database else ""

    @property
    def available(self) -> bool:
        return bool(self._database) and self._sf.is_configured

    def save(self, prompt: HandoffPrompt, response_text: str, report: ValidationReport, manifest: dict,
             accepted_with_errors: bool = False) -> RemoteSaveResult:
        if not self.available:
            return RemoteSaveResult(True, False, self.target, "configuration",
                                    "Snowflake is not configured or no database is set; nothing was sent.")
        sql = _MERGE.format(target=f"{quote_identifier(self._database.upper())}.{SCHEMA}.{TABLE}")
        params = (
            prompt.handoff_id, prompt.workflow_key, _ts(prompt.created_at), _ts(manifest.get("saved_at", "")),
            report.status, report.origin_confirmed, bool(accepted_with_errors and report.errors),
            prompt.sha256, report.response_sha256, json.dumps(list(prompt.metadata_tables)),
            json.dumps([{"index": b.index, "sql": b.sql, "category": b.category, "syntax_valid": b.syntax_valid,
                         "select_only": b.select_only, "executed": False} for b in report.sql_blocks]),
            prompt.text, response_text, APP_VERSION,
        )
        try:
            with self._sf.connection() as conn:
                cur = conn.cursor()
                try:
                    cur.execute(sql, params)
                finally:
                    cur.close()
        except SnowflakeServiceError as exc:
            return self._failure(exc)
        except Exception as exc:  # connector errors
            return self._failure(classify_exception(exc))
        return RemoteSaveResult(True, True, self.target)

    def _failure(self, exc: SnowflakeServiceError) -> RemoteSaveResult:
        hint = f" {SETUP_HINT}" if exc.error_category in ("not_found", "permission") else ""
        return RemoteSaveResult(True, False, self.target, exc.error_category, exc.message + hint)
