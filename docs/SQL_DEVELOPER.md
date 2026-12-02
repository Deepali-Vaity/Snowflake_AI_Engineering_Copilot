# SQL Developer module (Phase 4)

Sidebar -> **SQL Developer**. Manual Claude handoff: no API, no key. Only a single, reviewed, read-only SELECT
can run inside the app; DDL and DML are download-only and must be run manually in Snowflake.

## Workflow (five tabs)

| Tab | What happens |
|---|---|
| **1 Define and inspect** | Enter source (and optional target) database, schema, table, or use *Browse database* pick-lists. *Retrieve metadata and compare* reads the real columns, types, nullability, declared primary keys and row-count metadata from INFORMATION_SCHEMA over one connection, and compares the two structures. |
| **2 Claude prompt** | Business requirement, optional existing SQL (text or file) and constraints. Generates the structured prompt (persona, context, task, inputs, source/target metadata, the computed comparison, constraints, expected format, validation requirements). Copy, download, then take it to Claude Enterprise yourself. |
| **3 Response and analysis** | Paste Claude's reply (validated against the handoff contract) **or** paste SQL only. SQL blocks are extracted, split into single statements, parsed with SQLGlot (Snowflake dialect) and analysed against the real metadata. |
| **4 Execute and export** | Optional Snowflake compile check (`EXPLAIN`, nothing runs), then approval and execution of a single SELECT with a preview row limit. Real results are shown and downloadable. Every statement can be downloaded as a `.sql` file that states its origin and that it was not executed. |
| **History** | Audit-log operations (no SQL text or data) and the SQL-generation handoffs. |

## What is checked (and what is not)

Structure comparison (by column name): matched, type compatible / needs cast / lossy / incompatible,
nullable-into-NOT-NULL, columns only on one side (identity columns are not reported as "needs a value").
Name suggestions for unmatched columns are string-similarity hints only and labelled unverified.

Static SQL analysis, per statement: syntax; statement count; SELECT / DML / DDL classification; unknown tables;
**missing columns** (with "similar" suggestions) and **ambiguous columns** using real scopes (aliases, CTEs,
subqueries, correlation); **invalid or risky identifiers** (quoted lower-case names that will not match
upper-case objects); **join conditions** (comma join without condition, CROSS JOIN, constant ON); **possible
duplicate joins** (row multiplication, with an optional read-only key-uniqueness check on the real data);
**NULL handling** (`= NULL`, `NOT IN (subquery)`, filter on the right side of a LEFT JOIN, nullable join keys,
concatenating nullable columns); **data-type compatibility** (join keys, literal comparisons, INSERT mapping);
**missing filters** (large table without WHERE/LIMIT, UPDATE/DELETE without WHERE); INSERT target mapping
(unknown columns, column-count mismatch, unfilled NOT NULL columns, type conversions).

**Limits, stated plainly.** Parsing and these checks prove nothing about whether the SQL returns the *intended*
rows; they cannot check objects whose metadata was not loaded (the page offers to load tables the SQL
references); and Snowflake does not enforce keys, so "declared primary key" is not "unique". The Snowflake compile
check (`EXPLAIN`) is the authority on names and syntax; the key-uniqueness check is evidence about today's data.

## Execution rules (enforced in the service, tested)

1. Only exactly one read-only SELECT is eligible; anything else (DDL, DML, `SHOW`, `CALL`, multi-statement) is refused before anything is sent.
2. You approve one exact statement; approval is bound to a hash of its text, so changing a character voids it.
3. If the static analysis found errors (for example a cartesian join), approval also needs an explicit acknowledgement.
4. Optional preview wraps the SELECT in `SELECT * FROM (...) LIMIT n`; the global row cap and statement timeout always apply.
5. The session runs under the configured role only (`USE SECONDARY ROLES NONE`).

## Try it

Prerequisites: sample dataset built (`docs/SNOWFLAKE_DATA_FOUNDATION.md`), `.env` pointing at `COPILOT_SAMPLE_DB`.

**A. Full flow without Claude** (`streamlit run app.py` -> SQL Developer)
1. Tab 1: source `COPILOT_SAMPLE_DB` / `RAW` / `CUSTOMER_ALERT`; target `COPILOT_SAMPLE_DB` / `ANALYTICS` / `FACT_CUSTOMER_ALERT`; *Retrieve metadata and compare*. Expect 12 and 20 columns, 9 matched by name, `ALERT_KEY` shown as target-only with no "needs a value" note.
2. Tab 2: requirement `Load HIGH and CRITICAL alerts from 2025 into the fact table, with the customer's region and product.`; constraints `No CTEs.`; *Generate Claude prompt*. (This is the prompt you would paste into Claude Enterprise.)
3. Tab 3: mode *Claude's reply*, paste `data/sample_responses/sql_developer_test_fixture.md` after replacing the placeholder with your handoff id, leave the origin box **unticked** (it is a test fixture, not Claude output), *Validate and analyze*. Expect `VALID_WITH_WARNINGS` (only "origin not confirmed"), block 1 a runnable SELECT, block 2 an INSERT (DML, not runnable), and a prompt to *Load metadata for 1 referenced table(s)* (`RAW.CUSTOMER`). Press it.
4. Tab 4: statement 1, *Compile check in Snowflake*, tick the approval box, *Execute SELECT* (preview 100): real rows appear. Statement 2 (INSERT) shows the download-only message. Download either.

**B. Checks on flawed SQL** (tab 3, mode *SQL only*): paste `data/sample_sql/sql_developer_flawed_examples.sql`. It splits into 6 statements: 1 missing column (`SEVRITY`), 2 cartesian join, 3 `= NULL`, 4 ambiguous column plus LEFT-JOIN filter, 5 `DELETE` without WHERE (not runnable), 6 clean control. Statements 1-4 show errors; running one needs the extra acknowledgement.

**C. Duplicate-join evidence**: after analysing a query that joins `RAW.CUSTOMER` on `CUSTOMER_ID`, open *Check key uniqueness in the real data*. Expect **10 repeated key values** (the injected defect D02), even though the key is a declared primary key.

## Audit and history

Module `sql_developer`: `metadata_retrieval`, `structure_comparison`, `prompt_generation`, `sql_analysis`,
`sql_explain`, `sql_execution`, `key_probe`, `download_*`. Operation id, timestamp, status, duration and an
error category only; no SQL text, table names or data (a test enforces this). Handoffs created here appear in
the Claude Handoff Center history and can be saved locally and to Snowflake like any other.
