-- =============================================================================
-- 05_handoff_artifacts.sql : table that stores saved Claude Handoff Center results
-- =============================================================================
-- Creates GOVERNANCE.HANDOFF_ARTIFACT, the Snowflake copy of what "Save Result" writes locally.
-- This table holds YOUR saved work (prompts, pasted responses, SQL blocks), not sample data:
-- 99_reset_sample_objects.sql deliberately does NOT drop it.
-- Run it as the role the app uses (so that role owns the table): python scripts/setup_snowflake.py --step 05 --execute
-- Re-runnable (IF NOT EXISTS). Same rules as the other scripts: current role only, no grants.
-- SQL blocks are stored as DATA in a VARIANT column; nothing in this table is ever executed.
-- =============================================================================

-- @default
SET COPILOT_DB = 'AI_ENGINEERING_DB';

USE DATABASE IDENTIFIER($COPILOT_DB);

CREATE SCHEMA IF NOT EXISTS GOVERNANCE COMMENT = 'COPILOT_SYNTHETIC_SAMPLE: defect register and mappings';

CREATE TABLE IF NOT EXISTS GOVERNANCE.HANDOFF_ARTIFACT (
  HANDOFF_ID         VARCHAR(40)   NOT NULL,
  WORKFLOW           VARCHAR(40),
  CREATED_AT         TIMESTAMP_NTZ,
  SAVED_AT           TIMESTAMP_NTZ,
  VALIDATION_STATUS  VARCHAR(30),
  ORIGIN_CONFIRMED   BOOLEAN,
  SAVED_WITH_ERRORS  BOOLEAN,
  PROMPT_SHA256      VARCHAR(64),
  RESPONSE_SHA256    VARCHAR(64),
  METADATA_TABLES    VARIANT,
  SQL_BLOCKS         VARIANT,
  PROMPT_TEXT        VARCHAR,
  RESPONSE_TEXT      VARCHAR,
  LABEL              VARCHAR(60)   DEFAULT 'MANUALLY PROVIDED CLAUDE RESPONSE',
  SAVED_BY_ROLE      VARCHAR(100)  DEFAULT CURRENT_ROLE(),
  APP_VERSION        VARCHAR(30),
  CONSTRAINT PK_HANDOFF_ARTIFACT PRIMARY KEY (HANDOFF_ID)
) COMMENT = 'COPILOT_HANDOFF_ARTIFACTS: saved Claude Handoff Center results (user data, not sample data)';
