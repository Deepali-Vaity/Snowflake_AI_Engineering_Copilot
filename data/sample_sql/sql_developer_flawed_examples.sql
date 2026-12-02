-- Sample input for SQL Developer, "SQL only" mode. Paste the whole file: it is split into one statement each.
-- Every statement targets the synthetic dataset in COPILOT_SAMPLE_DB. Statement 6 is a clean control.

-- 1. Typo in a column name (SEVRITY)
SELECT a.ALERT_ID, a.SEVRITY FROM RAW.CUSTOMER_ALERT a WHERE a.ALERT_ID > 0;

-- 2. Comma join with no join condition (cartesian product)
SELECT a.ALERT_ID, c.REGION FROM RAW.CUSTOMER_ALERT a, RAW.CUSTOMER c WHERE a.ALERT_ID > 0;

-- 3. Comparison with NULL (never true)
SELECT ALERT_ID FROM RAW.CUSTOMER_ALERT WHERE RESOLVED_TS = NULL;

-- 4. Ambiguous column plus a LEFT JOIN that is silently an INNER JOIN
SELECT CUSTOMER_ID FROM RAW.CUSTOMER_ALERT a LEFT JOIN RAW.CUSTOMER c ON a.CUSTOMER_ID = c.CUSTOMER_ID WHERE c.REGION = 'EMEA';

-- 5. Destructive DML without WHERE (download-only; never executed by the app)
DELETE FROM RAW.CUSTOMER_ALERT;

-- 6. Clean control query
SELECT c.REGION, COUNT(*) AS alerts FROM RAW.CUSTOMER_ALERT a JOIN RAW.CUSTOMER c ON a.CUSTOMER_ID = c.CUSTOMER_ID WHERE a.SEVERITY = 'HIGH' GROUP BY c.REGION ORDER BY alerts DESC;
