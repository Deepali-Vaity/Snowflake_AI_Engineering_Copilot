# SQL Optimizer (Phase 5)

> A structurally simpler query is not necessarily faster. Performance must be measured using actual Snowflake execution evidence.

No AI or API is called. Claude Enterprise is used by **manual handoff** only: the app generates a prompt, you paste it into Claude, you paste the reply back.

## Workflow (Streamlit page "SQL Optimizer")

| Tab | What happens | Source of every figure |
|---|---|---|
| 1 Analyze | SQLGlot parse; complexity index; joins, subqueries, aggregates, windows, `SELECT *`, repeated expressions, cartesian joins, missing filters; formatted SQL (re-verified structurally); optional `EXPLAIN` | SQL text (derived) / Snowflake EXPLAIN |
| 2 Prompt | Original SQL + AST structure + real table metadata + EXPLAIN output (only if collected) + business constraints + symptoms + measured evidence | what you supplied |
| 3 Optimized SQL | Paste Claude's reply (validated) or type SQL yourself; compare structure, changed filters / joins / aggregations, static findings, EXPLAIN estimates | app analysis / Snowflake EXPLAIN |
| 4 Verify and measure | Result comparison on real data; measurement runs (cache off, alternating order) read back from `INFORMATION_SCHEMA.QUERY_HISTORY` | Snowflake |
| 5 Report | Downloadable Markdown report | the objects above |
| Snowflake history | Recent queries tagged by this app | Snowflake |
| Expert review | The general A-H SQL review workspace | -- |

## Snowflake evidence, and its limits

* `EXPLAIN USING TABULAR` is compile-time. Its `partitionsAssigned` / `bytesAssigned` are **estimates**, shown as such. The query is not run.
* Query history comes from the `INFORMATION_SCHEMA.QUERY_HISTORY` table function. `ACCOUNT_USAGE` is never assumed. That view does not report partitions scanned or spilled bytes, so the app does not show them.
* A figure Snowflake did not report is shown as empty / `n/a`, never `0`.
* Measurement disables the result cache (`USE_CACHED_RESULT=FALSE`), alternates run order and tags queries. The warehouse (disk) cache still applies. On small data, differences are noise; the verdict says so when ranges overlap or runs are few.
* If history cannot be read, no performance statement is made.

## Reply validation (enforced by the app, not only requested)

* an optimized SQL block must be identifiable (one is chosen, or you choose);
* result-affecting changes must be declared in the change log and flagged `NEEDS CONFIRMATION`;
* performance figures in the reply are accepted only if the **whole number** appears in the evidence you supplied; otherwise flagged `unsupported_performance_claim`;
* claims that SQL was run are flagged unless measured evidence was supplied;
* business constraints must be addressed in a "Constraint check".

The logic comparison is a heuristic. "No differences detected" is never proof of equivalence; only the result comparison gives evidence, and only for today's data.

## Execution rules

Only a single read-only `SELECT` approved by `SqlValidator` can run, with your approval bound to the statement hash and an extra acknowledgement when static analysis found errors. Nothing else is ever sent to Snowflake (EXPLAIN is sent only for an already-validated single SELECT). Audit entries hold no SQL, names or figures.

## Try it

Sample input: `data/sample_sql/slow_alerts_by_region.sql` (reference rewrite: `..._reference_rewrite.sql`). Test fixture reply: `data/sample_responses/sql_optimization_test_fixture.md` (hand-written, not Claude output).
