# Demo workflow: add LOCAL_ACCOUNT_CODE to FACT_CUSTOMER_ALERT

Open **Agent Orchestrator**. The orchestrator coordinates the other modules; the Claude steps are manual and nothing is deployed by the app.

| # | Step | Who / what | What you see |
|---|---|---|---|
| 1 | Start | You: requirement `Add LOCAL_ACCOUNT_CODE to FACT_CUSTOMER_ALERT`, target table `<DB>.ANALYTICS.FACT_CUSTOMER_ALERT`, new column `LOCAL_ACCOUNT_CODE` | Keyword classifier suggests *SQL development* (a rule, overridable) |
| 2 | Metadata discovery | App (Snowflake INFORMATION_SCHEMA, read-only) | Target and source structures; the column does not exist yet |
| 3 | SQL prompt | App | A prompt with the requirement and real metadata |
| 4 | Manual Claude handoff | **You**: copy the prompt into Claude Enterprise, paste the reply back, tick the origin box | Workflow state `WAITING_FOR_HUMAN` until you do |
| 5 | Validation | App (SQLGlot) | Each SQL block parsed; DDL/DML are marked "not executable here" |
| 6 | ETL mapping | App | Skipped when the reply contains no loading statement; otherwise an *inferred* mapping |
| 7 | DQ checks | App | Baseline rules generated from metadata. Rules for the new column are **not invented**: nullability, format and values need a business decision |
| 8 | Test generation | App | Test cases, all `NOT_RUN`, plus "column exists with the agreed type" with a read-only validation query |
| 9 | Human approval | **You**: note required | Approve = you are allowed to deploy **outside** this app. Reject cancels the workflow |
| 10 | Read-only verification | App (SELECT only) | Re-reads metadata: *column present: yes/no*, runs the baseline DQ checks and reports PASS/FAIL/ERROR as Snowflake returned them |
| 11 | Final report | App | Markdown report with every step, provenance labels and "No DDL or DML was executed" |

Deploying the reviewed `ALTER TABLE` is done by you in a Snowflake worksheet with a suitable role. Re-run step 10 afterwards (start the workflow again, or use **Retry** on a failed
verification) to see the column reported as present. A hand-written reply for testing is in `data/sample_responses/sql_generation_local_account_code_fixture.md`
(replace the id line; it is **not** Claude output).

Without Snowflake configured the workflow stops at step 2 with "Snowflake is not configured" and can be retried after you set up `.env`.
