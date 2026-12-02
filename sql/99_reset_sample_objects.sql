-- =============================================================================
-- !!! WARNING: THIS SCRIPT DELETES OBJECTS !!!   99_reset_sample_objects.sql
-- =============================================================================
-- It PERMANENTLY DROPS these sample objects (and all data in them) from the database named
-- in COPILOT_DB:
--     STAGING.STG_CUSTOMER_ALERT            (view)
--     ANALYTICS.FACT_CUSTOMER_ALERT         (table)
--     RAW.CUSTOMER_ALERT                    (table)
--     RAW.CUSTOMER                          (table)
--     RAW.PRODUCT                           (table)
--     GOVERNANCE.DQ_DEFECT_LOG              (table)
--     GOVERNANCE.SOURCE_TO_TARGET_MAP       (table)
--
-- It does NOT drop the database or any schema, and touches nothing else. If YOU have other
-- objects with these exact names that are not from this project, DO NOT RUN THIS SCRIPT.
-- Use Time Travel (UNDROP TABLE) within your retention window if you drop something by mistake.
--
-- SAFETY GATE: nothing is dropped unless you change CONFIRM_RESET below to exactly
--     DELETE-SAMPLE-OBJECTS
-- Otherwise the first statement fails (division by zero) and Snowflake stops the run.
-- CLI: python scripts/setup_snowflake.py --step reset --execute --confirm-reset DELETE-SAMPLE-OBJECTS
-- =============================================================================

-- @default
SET COPILOT_DB = 'AI_ENGINEERING_DB';

-- @confirm_gate
SET CONFIRM_RESET = 'NO';

-- Fails with "Division by zero" unless CONFIRM_RESET is exactly the confirmation phrase.
SELECT 1 / IFF($CONFIRM_RESET = 'DELETE-SAMPLE-OBJECTS', 1, 0) AS RESET_CONFIRMED;

USE DATABASE IDENTIFIER($COPILOT_DB);

DROP VIEW  IF EXISTS STAGING.STG_CUSTOMER_ALERT;
DROP TABLE IF EXISTS ANALYTICS.FACT_CUSTOMER_ALERT;
DROP TABLE IF EXISTS RAW.CUSTOMER_ALERT;
DROP TABLE IF EXISTS RAW.CUSTOMER;
DROP TABLE IF EXISTS RAW.PRODUCT;
DROP TABLE IF EXISTS GOVERNANCE.DQ_DEFECT_LOG;
DROP TABLE IF EXISTS GOVERNANCE.SOURCE_TO_TARGET_MAP;
