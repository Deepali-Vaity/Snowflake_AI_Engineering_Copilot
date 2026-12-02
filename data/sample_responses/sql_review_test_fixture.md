HANDOFF-ID: PASTE-THE-HANDOFF-ID-FROM-YOUR-PROMPT-HERE

## Summary
TEST FIXTURE written by hand (NOT Claude output): leave the origin box unticked. The fix changes what the query returns, so it is declared and needs confirmation.

## Result

### A. Original SQL
```sql
SELECT c.REGION, COUNT(*) AS n
FROM RAW.CUSTOMER_ALERT a, RAW.CUSTOMER c
WHERE a.CUSTOMER_ID = c.CUSTOMER_ID AND a.RESOLVED_TS = NULL
GROUP BY c.REGION
ORDER BY n DESC
```

### B. Issues identified
| ID | Dimension | Location | Issue |
|---|---|---|---|
| I-01 | NULL handling | WHERE | `RESOLVED_TS = NULL` is never true |
| I-02 | Join correctness | FROM | Comma join with the condition in WHERE |

### C. Severity
| ID | Severity | Why |
|---|---|---|
| I-01 | High | Returns no rows |
| I-02 | Low | Style |

### D. Explanation
**I-01**: comparing with NULL yields NULL, so the filter removes every row.

**I-02**: implicit joins hide the join condition.

### E. Corrected SQL
```sql
SELECT c.REGION, COUNT(*) AS n
FROM RAW.CUSTOMER_ALERT a
JOIN RAW.CUSTOMER c ON a.CUSTOMER_ID = c.CUSTOMER_ID
WHERE a.RESOLVED_TS IS NULL
GROUP BY c.REGION
ORDER BY n DESC
```

| Change | Issue ID | Alters business logic? |
|---|---|---|
| `= NULL` to `IS NULL` | I-01 | Yes |
| explicit JOIN | I-02 | No |

### F. Assumptions
- The query is meant to count UNRESOLVED alerts (NEEDS CONFIRMATION)
- RESOLVED_TS is NULL only for open alerts

### G. Validation queries
```sql
SELECT COUNT(*) AS rows_with_null_resolved FROM RAW.CUSTOMER_ALERT WHERE RESOLVED_TS IS NULL
```

### H. Test cases
| ID | Scenario | Data condition | Expected result | Related issue |
|---|---|---|---|---|
| T-01 | Open alert | RESOLVED_TS IS NULL | counted | I-01 |


## Assumptions
- Intent: count unresolved alerts (NEEDS CONFIRMATION)

## Risks and Validation
- Not executed; see section G.

<<END-OF-RESPONSE>>
