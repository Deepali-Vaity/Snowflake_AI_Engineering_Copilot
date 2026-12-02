-- =============================================================================
-- 01_database_setup.sql : database, schemas, tables, staging view (SYNTHETIC SAMPLE)
-- =============================================================================
-- Runs under YOUR CURRENT ROLE. It never switches role and never grants anything.
-- Required privileges (see docs/SNOWFLAKE_DATA_FOUNDATION.md for workarounds):
--   * USAGE on a warehouse (any size; XSMALL is enough)
--   * Database exists  : USAGE on it + CREATE SCHEMA on it
--     (or the four schemas already exist: USAGE + CREATE TABLE + CREATE VIEW on each)
--   * Database missing : CREATE DATABASE on the account
-- Re-runnable: everything is CREATE ... IF NOT EXISTS (view uses OR REPLACE).
-- All objects are tagged with the comment marker COPILOT_SYNTHETIC_SAMPLE so the
-- tooling can tell them apart from anything that is not ours.
--
-- Snowsight: run the whole file with "Run all". CLI: python scripts/setup_snowflake.py
-- Tags starting with "-- @" are instructions for scripts/setup_snowflake.py only.
-- =============================================================================

-- @default
SET COPILOT_DB = 'AI_ENGINEERING_DB';

-- @skip_if_database_exists
CREATE DATABASE IF NOT EXISTS IDENTIFIER($COPILOT_DB)
  COMMENT = 'COPILOT_SYNTHETIC_SAMPLE: automotive customer-alert engineering sample';

USE DATABASE IDENTIFIER($COPILOT_DB);

CREATE SCHEMA IF NOT EXISTS RAW        COMMENT = 'COPILOT_SYNTHETIC_SAMPLE: landing layer, source-shaped data';
CREATE SCHEMA IF NOT EXISTS STAGING    COMMENT = 'COPILOT_SYNTHETIC_SAMPLE: cleansing and joins';
CREATE SCHEMA IF NOT EXISTS ANALYTICS  COMMENT = 'COPILOT_SYNTHETIC_SAMPLE: reporting facts';
CREATE SCHEMA IF NOT EXISTS GOVERNANCE COMMENT = 'COPILOT_SYNTHETIC_SAMPLE: defect register and mappings';

-- NOTE: PRIMARY KEY constraints in Snowflake are informational and NOT enforced.
-- That is what allows the controlled duplicate-key defect in 03_inject_dq_defects.sql.

-- ---------------------------------------------------------------- RAW ----
CREATE TABLE IF NOT EXISTS RAW.PRODUCT (
  PRODUCT_ID   NUMBER(10,0)  NOT NULL,
  MODEL_CODE   VARCHAR(20)   NOT NULL,
  MODEL_NAME   VARCHAR(60),
  MODEL_YEAR   NUMBER(4,0),
  POWERTRAIN   VARCHAR(10),
  PLATFORM     VARCHAR(30),
  LAUNCH_DATE  DATE,
  IS_ACTIVE    BOOLEAN,
  LOAD_TS      TIMESTAMP_NTZ    DEFAULT SYSDATE(),
  CONSTRAINT PK_PRODUCT PRIMARY KEY (PRODUCT_ID)
) COMMENT = 'COPILOT_SYNTHETIC_SAMPLE: vehicle model catalogue';

CREATE TABLE IF NOT EXISTS RAW.CUSTOMER (
  CUSTOMER_ID       NUMBER(10,0)  NOT NULL,
  CUSTOMER_REF      VARCHAR(20),
  FULL_NAME         VARCHAR(100),
  EMAIL             VARCHAR(150),
  COUNTRY_CODE      VARCHAR(2),
  REGION            VARCHAR(20),
  CUSTOMER_SEGMENT  VARCHAR(15),
  REGISTERED_DATE   DATE,
  VIN               VARCHAR(17),
  PRODUCT_ID        NUMBER(10,0),
  IS_ACTIVE         BOOLEAN,
  LOAD_TS           TIMESTAMP_NTZ    DEFAULT SYSDATE(),
  CONSTRAINT PK_CUSTOMER PRIMARY KEY (CUSTOMER_ID)
) COMMENT = 'COPILOT_SYNTHETIC_SAMPLE: customers and the vehicle they own (fictional people, example.com emails)';

CREATE TABLE IF NOT EXISTS RAW.CUSTOMER_ALERT (
  ALERT_ID           NUMBER(12,0)  NOT NULL,
  CUSTOMER_ID        NUMBER(10,0),
  ALERT_TS           TIMESTAMP_NTZ(0),
  ALERT_TYPE         VARCHAR(20),
  ALERT_CODE         VARCHAR(12),
  SEVERITY           VARCHAR(10),
  ALERT_DESCRIPTION  VARCHAR(200),
  ODOMETER_KM        NUMBER(9,0),
  STATUS             VARCHAR(15),
  RESOLVED_TS        TIMESTAMP_NTZ(0),
  SOURCE_SYSTEM      VARCHAR(15),
  LOAD_TS            TIMESTAMP_NTZ    DEFAULT SYSDATE(),
  CONSTRAINT PK_CUSTOMER_ALERT PRIMARY KEY (ALERT_ID)
) COMMENT = 'COPILOT_SYNTHETIC_SAMPLE: vehicle alerts raised for customers';

-- ----------------------------------------------------------- GOVERNANCE ----
CREATE TABLE IF NOT EXISTS GOVERNANCE.DQ_DEFECT_LOG (
  DEFECT_CODE       VARCHAR(60)   NOT NULL,
  TARGET_SCHEMA     VARCHAR(30),
  TARGET_TABLE      VARCHAR(60),
  TARGET_COLUMN     VARCHAR(60),
  DEFECT_TYPE       VARCHAR(30),
  DESCRIPTION       VARCHAR(400),
  ROOT_CAUSE_CODE   VARCHAR(60),
  ROWS_AFFECTED     NUMBER(12,0),
  RECORDED_AT       TIMESTAMP_NTZ    DEFAULT SYSDATE(),
  CONSTRAINT PK_DQ_DEFECT_LOG PRIMARY KEY (DEFECT_CODE)
) COMMENT = 'COPILOT_SYNTHETIC_SAMPLE: register of deliberately injected data-quality defects';

CREATE TABLE IF NOT EXISTS GOVERNANCE.SOURCE_TO_TARGET_MAP (
  TARGET_SCHEMA        VARCHAR(30),
  TARGET_TABLE         VARCHAR(60),
  TARGET_COLUMN        VARCHAR(60),
  SOURCE_SCHEMA        VARCHAR(30),
  SOURCE_TABLE         VARCHAR(60),
  SOURCE_COLUMN        VARCHAR(60),
  TRANSFORMATION_RULE  VARCHAR(400)
) COMMENT = 'COPILOT_SYNTHETIC_SAMPLE: DECLARED (documented) source-to-target column mapping';

-- ------------------------------------------------------------ ANALYTICS ----
CREATE TABLE IF NOT EXISTS ANALYTICS.FACT_CUSTOMER_ALERT (
  ALERT_KEY         NUMBER(38,0) AUTOINCREMENT START 1 INCREMENT 1,
  ALERT_ID          NUMBER(12,0),
  CUSTOMER_ID       NUMBER(10,0),
  PRODUCT_ID        NUMBER(10,0),
  ALERT_TS          TIMESTAMP_NTZ(0),
  ALERT_DATE        DATE,
  ALERT_TYPE        VARCHAR(20),
  SEVERITY          VARCHAR(10),
  SEVERITY_RANK     NUMBER(1,0),
  ODOMETER_KM       NUMBER(9,0),
  STATUS            VARCHAR(15),
  IS_RESOLVED       BOOLEAN,
  RESOLUTION_HOURS  NUMBER(12,2),
  COUNTRY_CODE      VARCHAR(2),
  REGION            VARCHAR(20),
  CUSTOMER_SEGMENT  VARCHAR(15),
  MODEL_CODE        VARCHAR(20),
  POWERTRAIN        VARCHAR(10),
  SOURCE_SYSTEM     VARCHAR(15),
  LOAD_TS           TIMESTAMP_NTZ    DEFAULT SYSDATE(),
  CONSTRAINT PK_FACT_CUSTOMER_ALERT PRIMARY KEY (ALERT_KEY)
) COMMENT = 'COPILOT_SYNTHETIC_SAMPLE: one row per alert, enriched with customer and product attributes';

-- --------------------------------------------------------------- STAGING ----
-- Joins are LEFT JOINs on purpose: bad keys must surface as NULL attributes downstream,
-- not silently disappear. Source-to-target discovery reads this definition.
CREATE OR REPLACE VIEW STAGING.STG_CUSTOMER_ALERT
  COMMENT = 'COPILOT_SYNTHETIC_SAMPLE: alert enriched with customer and product; feeds FACT_CUSTOMER_ALERT'
AS
SELECT
  a.ALERT_ID,
  a.CUSTOMER_ID,
  c.PRODUCT_ID,
  a.ALERT_TS,
  TO_DATE(a.ALERT_TS) AS ALERT_DATE,
  a.ALERT_TYPE,
  a.SEVERITY,
  CASE a.SEVERITY WHEN 'CRITICAL' THEN 4 WHEN 'HIGH' THEN 3 WHEN 'MEDIUM' THEN 2 WHEN 'LOW' THEN 1 END AS SEVERITY_RANK,
  a.ODOMETER_KM,
  a.STATUS,
  IFF(a.STATUS IN ('RESOLVED', 'CLOSED'), TRUE, FALSE) AS IS_RESOLVED,
  DATEDIFF('minute', a.ALERT_TS, a.RESOLVED_TS) / 60.0 AS RESOLUTION_HOURS,
  c.COUNTRY_CODE,
  c.REGION,
  c.CUSTOMER_SEGMENT,
  p.MODEL_CODE,
  p.POWERTRAIN,
  a.SOURCE_SYSTEM
FROM RAW.CUSTOMER_ALERT a
LEFT JOIN RAW.CUSTOMER c ON a.CUSTOMER_ID = c.CUSTOMER_ID
LEFT JOIN RAW.PRODUCT  p ON c.PRODUCT_ID  = p.PRODUCT_ID;
