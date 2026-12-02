# Known limitations

Honest list of what the application does **not** do or cannot guarantee.

**AI and correctness**
- No AI is connected. Claude replies are accepted only through manual paste; their content is never verified, only their structure.
- Static analysis (SQLGlot parsing, lineage, structure checks, logic comparison) is heuristic. "No differences detected" is never proof of equivalence; parsing is not proof of correctness.
- A SQLGlot conversion is a draft. Semantic warnings (NULLs, dates, numeric precision, string comparison, transactions, procedures, identifiers) are rule based and can miss or over-report.
- Root-cause candidates are hypotheses ranked by matched checks (not probabilities). Only a person can confirm one.
- Test cases are generated from rules; expected values for business logic are missing unless the SQL or criteria state them (those gaps are listed, not guessed).

**Data and Snowflake**
- Lineage works on SQL text: dynamic SQL, stored procedure bodies, UDF internals and orchestration tools are not understood.
- INFORMATION_SCHEMA row counts are approximate; EXPLAIN figures are compile-time estimates; query history (INFORMATION_SCHEMA) has no partitions-scanned or spill columns; ACCOUNT_USAGE is not used.
- DQ queries scan tables and consume warehouse credits; results and rule definitions are stored locally (`outputs/dq_results/`), not in Snowflake.
- Sample rows read for RCA are real data and may be personal data; review before sharing.

**Application**
- Single-user local app: no login, no multi-user isolation (see docs/SECURITY.md).
- Workflow state survives only as metadata; an interrupted or restarted workflow must be started again (its prompts and SQL are deliberately not persisted).
- Log analysis caps at 200,000 lines and 5 MB; timestamps are parsed as written (no time-zone normalisation beyond explicit offsets); the rule set covers common Snowflake errors only.
- Redaction is pattern based (best effort).
- Excel files were generated and read back with openpyxl; they were not opened in Excel.
- Tested on Windows with Python 3.12 and a Snowflake trial account only. There is no CI pipeline.
