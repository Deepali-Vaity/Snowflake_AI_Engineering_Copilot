-- =============================================================================
-- 02_sample_data.sql : deterministic SYNTHETIC data, generated inside Snowflake
-- =============================================================================
-- Produces a CLEAN baseline: 24 products, 2,000 customers, 15,000 alerts, and the
-- fact table loaded from them. No real people, vehicles or companies: names are drawn
-- from short fictional lists, emails use the reserved example.com domain, VINs start
-- with "SYN", model names are invented.
-- Deterministic: values derive from HASH(row number, tag); no RANDOM() and no
-- dependence on the clock, so every run yields identical data.
-- Re-runnable: it TRUNCATES the sample tables first (only the objects created by 01).
-- Run 01 first. Run 03 afterwards to inject defects.
-- =============================================================================

-- @default
SET COPILOT_DB = 'AI_ENGINEERING_DB';

USE DATABASE IDENTIFIER($COPILOT_DB);

TRUNCATE TABLE RAW.PRODUCT;
TRUNCATE TABLE RAW.CUSTOMER;
TRUNCATE TABLE RAW.CUSTOMER_ALERT;
TRUNCATE TABLE ANALYTICS.FACT_CUSTOMER_ALERT;
DELETE FROM GOVERNANCE.DQ_DEFECT_LOG;

-- ------------------------------------------------------- PRODUCT (24) ----
INSERT INTO RAW.PRODUCT
  (PRODUCT_ID, MODEL_CODE, MODEL_NAME, MODEL_YEAR, POWERTRAIN, PLATFORM, LAUNCH_DATE, IS_ACTIVE)
WITH g AS (
  SELECT ROW_NUMBER() OVER (ORDER BY SEQ4()) AS n
  FROM TABLE(GENERATOR(ROWCOUNT => 24))
)
SELECT
  n,
  'AX-' || LPAD((MOD(n - 1, 8) + 1)::VARCHAR, 2, '0') || '-' || (2022 + FLOOR((n - 1) / 8))::VARCHAR,
  GET(ARRAY_CONSTRUCT('Aster','Boreal','Cirrus','Dune','Ember','Fjord','Gale','Helix'), MOD(n - 1, 8))::VARCHAR,
  2022 + FLOOR((n - 1) / 8),
  GET(ARRAY_CONSTRUCT('ICE','HEV','PHEV','BEV'), MOD(n - 1, 4))::VARCHAR,
  GET(ARRAY_CONSTRUCT('MQ-A','MQ-B','MQ-C'), MOD(n - 1, 3))::VARCHAR,
  DATE_FROM_PARTS(2022 + FLOOR((n - 1) / 8)::INT, 3, 1),
  NOT (FLOOR((n - 1) / 8) = 0 AND MOD(n, 5) = 0)
FROM g;

-- ----------------------------------------------------- CUSTOMER (2,000) ----
INSERT INTO RAW.CUSTOMER
  (CUSTOMER_ID, CUSTOMER_REF, FULL_NAME, EMAIL, COUNTRY_CODE, REGION, CUSTOMER_SEGMENT,
   REGISTERED_DATE, VIN, PRODUCT_ID, IS_ACTIVE)
WITH g AS (
  SELECT ROW_NUMBER() OVER (ORDER BY SEQ4()) AS n
  FROM TABLE(GENERATOR(ROWCOUNT => 2000))
),
names AS (
  SELECT
    n,
    GET(ARRAY_CONSTRUCT('Alex','Bianca','Chen','Dara','Elias','Farah','Goran','Hana',
                        'Ivo','Jules','Kira','Luca','Mina','Noor','Oskar','Priya'),
        MOD(ABS(HASH(n, 'fn')), 16))::VARCHAR AS first_name,
    GET(ARRAY_CONSTRUCT('Ashford','Bellini','Castell','Dumont','Eriksen','Fontaine','Grayson','Hollis',
                        'Ibarra','Jansen','Kovacs','Lindqvist','Moreau','Novak','Okafor','Petrov'),
        MOD(ABS(HASH(n, 'ln')), 16))::VARCHAR AS last_name,
    MOD(ABS(HASH(n, 'cty')), 8) AS cty_idx
  FROM g
)
SELECT
  n,
  'CUST-' || LPAD(n::VARCHAR, 6, '0'),
  first_name || ' ' || last_name,
  LOWER(first_name || '.' || last_name) || '.' || n::VARCHAR || '@example.com',
  GET(ARRAY_CONSTRUCT('DE','FR','GB','IT','ES','SE','US','JP'), cty_idx)::VARCHAR,
  GET(ARRAY_CONSTRUCT('EMEA','EMEA','EMEA','EMEA','EMEA','EMEA','NORTH_AMERICA','APAC'), cty_idx)::VARCHAR,
  GET(ARRAY_CONSTRUCT('RETAIL','RETAIL','RETAIL','FLEET','LEASING'), MOD(ABS(HASH(n, 'seg')), 5))::VARCHAR,
  DATEADD(day, MOD(ABS(HASH(n, 'reg')), 1000), '2022-01-01'::DATE),
  'SYN' || LPAD((ABS(HASH(n, 'vin')) % 100000000000000)::VARCHAR, 14, '0'),
  MOD(ABS(HASH(n, 'prod')), 24) + 1,
  MOD(ABS(HASH(n, 'act')), 20) <> 0
FROM names;

-- -------------------------------------------------- CUSTOMER_ALERT (15,000) ----
INSERT INTO RAW.CUSTOMER_ALERT
  (ALERT_ID, CUSTOMER_ID, ALERT_TS, ALERT_TYPE, ALERT_CODE, SEVERITY, ALERT_DESCRIPTION,
   ODOMETER_KM, STATUS, RESOLVED_TS, SOURCE_SYSTEM)
WITH g AS (
  SELECT ROW_NUMBER() OVER (ORDER BY SEQ4()) AS n
  FROM TABLE(GENERATOR(ROWCOUNT => 15000))
),
base AS (
  SELECT
    n,
    MOD(ABS(HASH(n, 'cust')), 2000) + 1 AS customer_id,
    DATEADD(second, MOD(ABS(HASH(n, 'ts')), 47000000), '2025-01-01'::TIMESTAMP_NTZ) AS alert_ts,
    GET(ARRAY_CONSTRUCT('BATTERY','BRAKE','ENGINE','TIRE_PRESSURE','SOFTWARE','SERVICE_DUE','CHARGING'),
        MOD(ABS(HASH(n, 'type')), 7))::VARCHAR AS alert_type,
    GET(ARRAY_CONSTRUCT('LOW','LOW','LOW','MEDIUM','MEDIUM','HIGH','CRITICAL'),
        MOD(ABS(HASH(n, 'sev')), 7))::VARCHAR AS severity,
    GET(ARRAY_CONSTRUCT('OPEN','ACKNOWLEDGED','RESOLVED','RESOLVED','CLOSED','CLOSED'),
        MOD(ABS(HASH(n, 'st')), 6))::VARCHAR AS status,
    MOD(ABS(HASH(n, 'code')), 40) + 100 AS code_no,
    MOD(ABS(HASH(n, 'odo')), 200000) + 100 AS odometer_km,
    MOD(ABS(HASH(n, 'res')), 43200) + 5 AS resolve_minutes,
    GET(ARRAY_CONSTRUCT('TELEMATICS','TELEMATICS','DEALER','CALL_CENTER'),
        MOD(ABS(HASH(n, 'src')), 4))::VARCHAR AS source_system
  FROM g
)
SELECT
  n,
  customer_id,
  alert_ts,
  alert_type,
  LEFT(alert_type, 3) || '-' || code_no::VARCHAR,
  severity,
  INITCAP(REPLACE(alert_type, '_', ' ')) || ' alert ' || LEFT(alert_type, 3) || '-' || code_no::VARCHAR,
  odometer_km,
  status,
  IFF(status IN ('RESOLVED', 'CLOSED'), DATEADD(minute, resolve_minutes, alert_ts), NULL),
  source_system
FROM base;

-- ------------------------------------------- FACT load (staging -> analytics) ----
INSERT INTO ANALYTICS.FACT_CUSTOMER_ALERT
  (ALERT_ID, CUSTOMER_ID, PRODUCT_ID, ALERT_TS, ALERT_DATE, ALERT_TYPE, SEVERITY, SEVERITY_RANK,
   ODOMETER_KM, STATUS, IS_RESOLVED, RESOLUTION_HOURS, COUNTRY_CODE, REGION, CUSTOMER_SEGMENT,
   MODEL_CODE, POWERTRAIN, SOURCE_SYSTEM)
SELECT
  ALERT_ID, CUSTOMER_ID, PRODUCT_ID, ALERT_TS, ALERT_DATE, ALERT_TYPE, SEVERITY, SEVERITY_RANK,
  ODOMETER_KM, STATUS, IS_RESOLVED, RESOLUTION_HOURS, COUNTRY_CODE, REGION, CUSTOMER_SEGMENT,
  MODEL_CODE, POWERTRAIN, SOURCE_SYSTEM
FROM STAGING.STG_CUSTOMER_ALERT;

-- ------------------------------ Declared source-to-target mapping (documentation) ----
-- This table DOCUMENTS the load above. It is authored, not discovered; the Explorer labels it "declared".
DELETE FROM GOVERNANCE.SOURCE_TO_TARGET_MAP;

INSERT INTO GOVERNANCE.SOURCE_TO_TARGET_MAP
  (TARGET_SCHEMA, TARGET_TABLE, TARGET_COLUMN, SOURCE_SCHEMA, SOURCE_TABLE, SOURCE_COLUMN, TRANSFORMATION_RULE)
SELECT * FROM VALUES
  ('ANALYTICS','FACT_CUSTOMER_ALERT','ALERT_ID',         'STAGING','STG_CUSTOMER_ALERT','ALERT_ID',         'Direct copy'),
  ('ANALYTICS','FACT_CUSTOMER_ALERT','CUSTOMER_ID',      'STAGING','STG_CUSTOMER_ALERT','CUSTOMER_ID',      'Direct copy'),
  ('ANALYTICS','FACT_CUSTOMER_ALERT','PRODUCT_ID',       'STAGING','STG_CUSTOMER_ALERT','PRODUCT_ID',       'Direct copy (originates in RAW.CUSTOMER.PRODUCT_ID)'),
  ('ANALYTICS','FACT_CUSTOMER_ALERT','ALERT_TS',         'STAGING','STG_CUSTOMER_ALERT','ALERT_TS',         'Direct copy'),
  ('ANALYTICS','FACT_CUSTOMER_ALERT','ALERT_DATE',       'STAGING','STG_CUSTOMER_ALERT','ALERT_DATE',       'TO_DATE(ALERT_TS)'),
  ('ANALYTICS','FACT_CUSTOMER_ALERT','ALERT_TYPE',       'STAGING','STG_CUSTOMER_ALERT','ALERT_TYPE',       'Direct copy'),
  ('ANALYTICS','FACT_CUSTOMER_ALERT','SEVERITY',         'STAGING','STG_CUSTOMER_ALERT','SEVERITY',         'Direct copy'),
  ('ANALYTICS','FACT_CUSTOMER_ALERT','SEVERITY_RANK',    'STAGING','STG_CUSTOMER_ALERT','SEVERITY_RANK',    'CRITICAL=4, HIGH=3, MEDIUM=2, LOW=1, otherwise NULL'),
  ('ANALYTICS','FACT_CUSTOMER_ALERT','ODOMETER_KM',      'STAGING','STG_CUSTOMER_ALERT','ODOMETER_KM',      'Direct copy'),
  ('ANALYTICS','FACT_CUSTOMER_ALERT','STATUS',           'STAGING','STG_CUSTOMER_ALERT','STATUS',           'Direct copy'),
  ('ANALYTICS','FACT_CUSTOMER_ALERT','IS_RESOLVED',      'STAGING','STG_CUSTOMER_ALERT','IS_RESOLVED',      'STATUS IN (RESOLVED, CLOSED)'),
  ('ANALYTICS','FACT_CUSTOMER_ALERT','RESOLUTION_HOURS', 'STAGING','STG_CUSTOMER_ALERT','RESOLUTION_HOURS', 'Minutes between ALERT_TS and RESOLVED_TS divided by 60'),
  ('ANALYTICS','FACT_CUSTOMER_ALERT','COUNTRY_CODE',     'STAGING','STG_CUSTOMER_ALERT','COUNTRY_CODE',     'Direct copy (from RAW.CUSTOMER)'),
  ('ANALYTICS','FACT_CUSTOMER_ALERT','REGION',           'STAGING','STG_CUSTOMER_ALERT','REGION',           'Direct copy (from RAW.CUSTOMER)'),
  ('ANALYTICS','FACT_CUSTOMER_ALERT','CUSTOMER_SEGMENT', 'STAGING','STG_CUSTOMER_ALERT','CUSTOMER_SEGMENT', 'Direct copy (from RAW.CUSTOMER)'),
  ('ANALYTICS','FACT_CUSTOMER_ALERT','MODEL_CODE',       'STAGING','STG_CUSTOMER_ALERT','MODEL_CODE',       'Direct copy (from RAW.PRODUCT)'),
  ('ANALYTICS','FACT_CUSTOMER_ALERT','POWERTRAIN',       'STAGING','STG_CUSTOMER_ALERT','POWERTRAIN',       'Direct copy (from RAW.PRODUCT)'),
  ('ANALYTICS','FACT_CUSTOMER_ALERT','SOURCE_SYSTEM',    'STAGING','STG_CUSTOMER_ALERT','SOURCE_SYSTEM',    'Direct copy');
