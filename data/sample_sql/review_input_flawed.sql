-- Sample input for the SQL Optimizer (review) page. Intended business meaning:
--   'Count UNRESOLVED alerts per customer region.'
-- Planted problems: a comparison with NULL (never true) and an implicit comma join.
SELECT c.REGION, COUNT(*) AS n
FROM RAW.CUSTOMER_ALERT a, RAW.CUSTOMER c
WHERE a.CUSTOMER_ID = c.CUSTOMER_ID AND a.RESOLVED_TS = NULL
GROUP BY c.REGION
ORDER BY n DESC;
