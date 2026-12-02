# SQL Review (Phase 5)

Sidebar -> **SQL Optimizer** (the review workspace). Manual Claude handoff: no API, no key. Claude cannot run SQL;
the app checks what comes back and gathers real evidence from Snowflake with read-only operations.

## What you ask Claude for

The prompt (`SQL_REVIEW` template) makes Claude act as a *Senior Snowflake SQL Developer and Data Engineering
Reviewer* and evaluate the SQL on **11 dimensions**: syntax and compatibility, join correctness, duplicate record
risk, NULL handling, data type compatibility, filtering, aggregation, window functions, performance,
maintainability, security. It must return **A. Original SQL, B. Issues, C. Severity, D. Explanation, E. Corrected
SQL, F. Assumptions, G. Validation queries, H. Test cases**, must not silently change business logic, must mark each
assumption needing a human with `NEEDS CONFIRMATION`, and must not claim execution or validation unless actual
results are supplied.

The prompt is grounded with: the SQL verbatim, your stated business intent, the **real structure of every table the
SQL references** (read from INFORMATION_SCHEMA), and "findings computed by this application" (static checks and an
optional Snowflake `EXPLAIN` compile result), each labelled as *not AI and not Snowflake validation*. You may add
**actual results** (EXPLAIN output, query results, error text); only then may the reviewer discuss results.

## Workflow (five tabs)

| Tab | What happens |
|---|---|
| **1 SQL and context** | Paste or upload one statement and state the intent. *Analyze and load metadata* reads every referenced table and runs the static analysis (same engine as SQL Developer); optional `EXPLAIN` compile check. |
| **2 Review prompt** | Edit the app findings, optionally add actual results, generate, copy or download the prompt. |
| **3 Review reply** | Paste Claude's reply and validate it (see below). Shows what a human must decide, the issues by severity, sections A-H, and the corrected SQL checked by the app. Save locally and optionally to Snowflake. |
| **4 Verify and export** | Run **both** queries (original and corrected) on the real data and compare the result sets; run the validation queries from section G; download corrected SQL, validation queries or the full review. |
| **History** | Audit operations (no SQL text or data) and review handoffs. |

## What the reply validation enforces

| Check | Level |
|---|---|
| Handoff id, `Summary/Result/Assumptions/Risks and Validation` headings, end marker, no credentials, SQL parses | error (general contract) |
| Sections A-H all present | error each |
| **A reproduces the SQL you supplied** (ignoring case, whitespace, comments, trailing `;`) | **error** if altered |
| **Corrected SQL vs original**: structural comparison of tables, join kinds, predicates, grouping, aggregates, windows, projections, DISTINCT, LIMIT, set operations | change list shown |
| A change that can alter results but the change log says no (`No`), or no `Yes/Unsure` anywhere | warning: *silent logic change* |
| Result-affecting change but section F lists nothing marked `NEEDS CONFIRMATION` | warning |
| Severity not one of Critical/High/Medium/Low/Info; issue IDs inconsistent across B, C, D | warning |
| Validation queries in G are not single read-only SELECTs; no test-case table in H | warning |
| **Reply says SQL was run/validated but you supplied no actual results** | warning: *unsupported execution claim* |
| Origin not confirmed | warning (a pasted reply is "manually provided" until you confirm it) |

Hedged or negated sentences ("you should run...", "I cannot execute SQL") and claims inside code blocks are not
flagged. If you supplied actual results, claims are shown as info so you can check them against your evidence.

## Verifying a correction on real data

*Run both and compare* executes the original and the corrected query (each must be a single read-only SELECT; you
approve both; analysis errors need an extra acknowledgement) and compares the **result sets** ignoring row order and
numeric representation. Outcomes: **identical**, **different** (with sample rows from each side), or
**inconclusive** (a result hit the row cap). Identical means identical *on today's data*; it is evidence, not proof.

## Limits, stated plainly

- The logic comparison is a **heuristic**. "No logic differences detected" is not proof of equivalence, and a reported
  difference is not proof the result changes. The data comparison is the real evidence, for the data you have.
- Parsing and static analysis cannot prove the SQL is semantically correct or that the review is right.
- Reviewing one statement at a time; stored procedures and multi-statement scripts are not supported yet.
- I could not test with real Claude Enterprise replies during development; replies in tests are hand-written fixtures.

## Try it

Files: `data/sample_sql/review_input_flawed.sql` (planted bugs: `= NULL`, comma join),
`data/sample_responses/sql_review_test_fixture.md` (a hand-written reply, **not** Claude output).

1. `streamlit run app.py` -> **SQL Optimizer**.
2. Tab 1: paste the sample SQL; intent `Count unresolved alerts per customer region`; tick the EXPLAIN box; *Analyze and load metadata*. Expect 2 tables loaded, a static **error** (`= NULL` is never true) and "Snowflake compiled the query successfully".
3. Tab 2: *Generate review prompt* (this is what you would paste into Claude Enterprise).
4. Tab 3: paste the fixture after replacing `PASTE-THE-HANDOFF-ID-FROM-YOUR-PROMPT-HERE` with your handoff id; leave the origin box **unticked**; *Validate review*. Expect `VALID_WITH_WARNINGS` (only "origin not confirmed"), a **Human confirmation required** box listing the assumption and the app-detected change (`RESOLVED_TS = NULL` -> `IS NULL`).
5. Tab 4: tick the acknowledgement and approval, *Run both and compare*. On the sample data the original returns **0 rows** and the corrected query returns **3 regions**, so the "fix" changes the business result, exactly what the confirmation box warned about.
6. Make it fail on purpose, then re-validate: change `| I-01 | Yes |` to `No` in the change log (warning: silent logic change); edit the SQL inside section A (error: original modified); add the sentence `I ran this query in Snowflake and it returned 412 rows.` to the Summary (warning: unsupported execution claim).

## Audit

Module `sql_review`: `review_prepare`, `review_prompt`, `review_validation`, `results_comparison`, `download_*`.
Operation id, timestamp, status, duration and an error category only; no SQL, names, intent or data (tests enforce it).
