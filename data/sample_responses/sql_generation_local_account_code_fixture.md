HANDOFF-ID: REPLACE-WITH-THE-ID-FROM-YOUR-PROMPT

<!-- TEST FIXTURE: hand-written, NOT Claude output. Replace the id above with the handoff id of the prompt the orchestrator generated, and tick the origin
     checkbox only if you really pasted a reply from Claude yourself. -->

## Summary
Adds LOCAL_ACCOUNT_CODE to ANALYTICS.FACT_CUSTOMER_ALERT. TEST FIXTURE (not Claude output).

## Result

### Read-only preview
```sql
SELECT ALERT_KEY, ALERT_ID FROM ANALYTICS.FACT_CUSTOMER_ALERT LIMIT 10
```

### Change (review before running)
```sql
-- REVIEW REQUIRED BEFORE EXECUTION
ALTER TABLE ANALYTICS.FACT_CUSTOMER_ALERT ADD COLUMN LOCAL_ACCOUNT_CODE VARCHAR(20)
```

| Target column | Source expression | Cast/NULL handling |
|---|---|---|
| LOCAL_ACCOUNT_CODE | none supplied | NULL for existing rows |

## Assumptions
- Length 20 and NULL allowed. NEEDS CONFIRMATION with the business owner.

## Risks and Validation
- Nothing was executed.

<<END-OF-RESPONSE>>
