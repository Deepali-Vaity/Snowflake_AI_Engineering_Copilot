-- Sample input for the "SQL optimization" workflow (deliberately inefficient).
-- Against the synthetic dataset in COPILOT_SAMPLE_DB. Read-only.
SELECT c.REGION,
       c.CUSTOMER_SEGMENT,
       COUNT(*) AS alerts,
       AVG(DATEDIFF('hour', a.ALERT_TS, a.RESOLVED_TS)) AS avg_resolution_hours
FROM RAW.CUSTOMER_ALERT a, RAW.CUSTOMER c
WHERE a.CUSTOMER_ID = c.CUSTOMER_ID
  AND TO_CHAR(a.ALERT_TS, 'YYYY-MM') = '2025-06'
  AND UPPER(a.SEVERITY) IN ('HIGH', 'CRITICAL')
  AND a.CUSTOMER_ID IN (SELECT CUSTOMER_ID FROM RAW.CUSTOMER WHERE IS_ACTIVE = TRUE)
GROUP BY c.REGION, c.CUSTOMER_SEGMENT
ORDER BY alerts DESC, c.REGION, c.CUSTOMER_SEGMENT;
