HANDOFF-ID: PASTE-THE-HANDOFF-ID-FROM-YOUR-PROMPT-HERE

## Summary
TEST FIXTURE written by hand to exercise the SQL Developer checks. It is NOT Claude output, so leave the origin box unticked.
It previews the rows and then loads them into the fact table with an explicit column mapping.

## Result
**Preview (read-only)**

```sql
SELECT a.ALERT_ID, a.CUSTOMER_ID, c.PRODUCT_ID, a.ALERT_TS, a.ALERT_TYPE, a.SEVERITY, c.REGION
FROM RAW.CUSTOMER_ALERT a
LEFT JOIN RAW.CUSTOMER c ON a.CUSTOMER_ID = c.CUSTOMER_ID
WHERE a.SEVERITY IN ('HIGH', 'CRITICAL')
  AND a.ALERT_TS >= '2025-01-01'::TIMESTAMP_NTZ
  AND a.ALERT_TS <  '2026-01-01'::TIMESTAMP_NTZ
```

**Load (download only; run it manually in Snowflake after review)**

```sql
-- REVIEW REQUIRED BEFORE EXECUTION
INSERT INTO ANALYTICS.FACT_CUSTOMER_ALERT
  (ALERT_ID, CUSTOMER_ID, PRODUCT_ID, ALERT_TS, ALERT_TYPE, SEVERITY, REGION)
SELECT a.ALERT_ID, a.CUSTOMER_ID, c.PRODUCT_ID, a.ALERT_TS, a.ALERT_TYPE, a.SEVERITY, c.REGION
FROM RAW.CUSTOMER_ALERT a
LEFT JOIN RAW.CUSTOMER c ON a.CUSTOMER_ID = c.CUSTOMER_ID
WHERE a.SEVERITY IN ('HIGH', 'CRITICAL')
  AND a.ALERT_TS >= '2025-01-01'::TIMESTAMP_NTZ
  AND a.ALERT_TS <  '2026-01-01'::TIMESTAMP_NTZ
```

| Target column | Source expression | Notes |
|---|---|---|
| ALERT_ID | a.ALERT_ID | direct |
| REGION | c.REGION | NULL when the alert's customer does not exist |

## Assumptions
- `RAW.CUSTOMER_ALERT.CUSTOMER_ID` should match `RAW.CUSTOMER`; unmatched alerts keep a NULL region (LEFT JOIN).
- The fact table's `ALERT_KEY` is an identity column filled by Snowflake.

## Risks and Validation
- `RAW.CUSTOMER` can contain duplicate customer ids, which would duplicate alerts in the join; check key uniqueness first.

<<END-OF-RESPONSE>>
