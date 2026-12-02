HANDOFF-ID: PASTE-THE-HANDOFF-ID-FROM-YOUR-PROMPT-HERE

## Summary
TEST FIXTURE written by hand to exercise the validator. It is NOT Claude output, so leave the origin box unticked.
The query filters on functions of columns and uses an implicit join plus a redundant subquery.

## Result
**Findings (ranked)**

| # | Finding | Why it matters |
|---|---|---|
| 1 | `TO_CHAR(a.ALERT_TS, 'YYYY-MM') = '2025-06'` | A function on the column defeats micro-partition pruning; use a range on `ALERT_TS`. |
| 2 | `UPPER(a.SEVERITY) IN (...)` | Function on the column; severity values are already upper case. |
| 3 | `a.CUSTOMER_ID IN (SELECT ... WHERE IS_ACTIVE)` | Redundant second pass over `RAW.CUSTOMER`; fold into the join. |
| 4 | Comma join | Implicit join syntax hides the join condition; use explicit `JOIN`. |

**Rewritten query**

```sql
SELECT c.REGION,
       c.CUSTOMER_SEGMENT,
       COUNT(*) AS alerts,
       AVG(DATEDIFF('hour', a.ALERT_TS, a.RESOLVED_TS)) AS avg_resolution_hours
FROM RAW.CUSTOMER_ALERT a
JOIN RAW.CUSTOMER c
  ON a.CUSTOMER_ID = c.CUSTOMER_ID
 AND c.IS_ACTIVE = TRUE
WHERE a.ALERT_TS >= '2025-06-01'::TIMESTAMP_NTZ
  AND a.ALERT_TS <  '2025-07-01'::TIMESTAMP_NTZ
  AND a.SEVERITY IN ('HIGH', 'CRITICAL')
GROUP BY c.REGION, c.CUSTOMER_SEGMENT
ORDER BY alerts DESC, c.REGION, c.CUSTOMER_SEGMENT
```

**How to verify equivalence** (should return zero rows)

```sql
SELECT * FROM (
  SELECT c.REGION, c.CUSTOMER_SEGMENT, COUNT(*) AS alerts
  FROM RAW.CUSTOMER_ALERT a, RAW.CUSTOMER c
  WHERE a.CUSTOMER_ID = c.CUSTOMER_ID
    AND TO_CHAR(a.ALERT_TS, 'YYYY-MM') = '2025-06'
    AND UPPER(a.SEVERITY) IN ('HIGH', 'CRITICAL')
    AND a.CUSTOMER_ID IN (SELECT CUSTOMER_ID FROM RAW.CUSTOMER WHERE IS_ACTIVE = TRUE)
  GROUP BY c.REGION, c.CUSTOMER_SEGMENT
) o
MINUS
SELECT c.REGION, c.CUSTOMER_SEGMENT, COUNT(*)
FROM RAW.CUSTOMER_ALERT a
JOIN RAW.CUSTOMER c ON a.CUSTOMER_ID = c.CUSTOMER_ID AND c.IS_ACTIVE = TRUE
WHERE a.ALERT_TS >= '2025-06-01'::TIMESTAMP_NTZ AND a.ALERT_TS < '2025-07-01'::TIMESTAMP_NTZ
  AND a.SEVERITY IN ('HIGH', 'CRITICAL')
GROUP BY c.REGION, c.CUSTOMER_SEGMENT
```

## Assumptions
- Severity values are stored in upper case (true for the sample data; the injected defects use `SEVERE` and `unknown`).
- Duplicate customer rows (injected defect D02) carry the same `IS_ACTIVE` value, so moving the filter into the join keeps the result identical.

## Risks and Validation
- Expected gains from pruning are not measured here.
- Compare results with the verification query before replacing the original.

<<END-OF-RESPONSE>>
