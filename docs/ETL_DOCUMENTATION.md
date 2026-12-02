# ETL Documentation Generator (Phase 6)

No AI or API is called. Claude Enterprise is used by **manual handoff** only, and only for complex logic.

> Mappings are **inferred** from the SQL text and Snowflake metadata. They are not confirmed mappings. Only a person can mark a row "Confirmed by reviewer".

## Workflow (Streamlit page "ETL Documentation")

| Tab | What happens |
|---|---|
| 1 Inputs | Source table, target table (both optional), transformation SQL, business requirement, optional existing documentation. Reads **metadata only** (INFORMATION_SCHEMA, SHOW PRIMARY KEYS) for the source, target and every table the SQL references. No table data is read and the SQL is never executed. |
| 2 Parsed SQL | SQLGlot: referenced tables, table and column aliases, selected columns with their transformation kind, joins, filters, CTEs, GROUP BY / DISTINCT / UNION, other statements in the script (TRUNCATE ...). |
| 3 Mapping | Source-to-target mapping with certainty, uncertain mappings and why, target columns not loaded, source columns not carried over, reviewer decision and manual explanation per row. |
| 4 Claude handoff | For complex or uncertain columns: a structured prompt; paste the reply back; it is validated; explanations can be attached as *manually supplied* text. |
| 5 Document and export | Markdown document (15 sections), Excel mapping (openpyxl), SQL reference file, generated validation queries. Optional save to `outputs/documentation/`. |

## Supported statements

`INSERT ... SELECT` (with or without a column list), `MERGE` (UPDATE SET and INSERT branches), `CREATE [OR REPLACE] TABLE/VIEW ... AS SELECT`, and a plain `SELECT` (matched to the target by name only, so always uncertain). CTEs, derived tables, UNION, `SELECT *` (expanded with metadata), window functions and scalar subqueries are handled; `INSERT ... VALUES` has no column lineage.

## Certainty vocabulary

| Value | Meaning |
|---|---|
| INFERRED - DIRECT | One source column is copied unchanged; the name was resolved without ambiguity |
| INFERRED - DERIVED | The target value is computed from source columns or constants |
| UNCERTAIN | Ambiguous or unresolved column, positional match with a different name, `SELECT *` without metadata, subquery, matched by name only, target column missing from metadata ... (the reasons are listed) |
| UNMAPPED | A target column the SQL does not load (identity / default / nullable are `info`; NOT NULL without default is a `warning`) |
| Reviewer decision | `Not reviewed` (default), `Confirmed by reviewer`, `Rejected by reviewer`. Set only by a person; never changes the inferred certainty |

## Document sections

Business objective (your text, verbatim) - Technical objective - Source systems - Source tables - Target tables - Column mapping - Transformation logic - Join conditions - Filtering conditions - Primary keys - Dependencies - Data quality considerations - Assumptions - Deployment considerations - Validation queries - Data type mappings - Business rules (only what the SQL or your requirement states; unknowns listed) - Error handling recommendations - Testing requirements - Evidence summary (Confirmed fact / Inferred / Unknown / Assumption requiring validation). Each section states where its content comes from (SQL, metadata, user). Existing documentation goes to an appendix, unverified, with a check for table names that do not appear in the SQL.

## Exports

* **Markdown** - the document.
* **Excel** (`openpyxl`): sheets README, Mapping, Uncertain, Unmapped target, Source not mapped, Data type mappings, Joins, Filters, Data quality, Validation queries. Text is stored as text (never as a formula); uncertain rows are shaded.
* **SQL reference** - your SQL exactly as supplied, a formatted copy when it re-verifies, and the generated validation queries (read-only SELECTs, **not executed**).

## Claude handoff rules

The prompt contains the SQL, the inferred mapping (labelled inferred), real table metadata and the list of columns to explain. The reply is validated: only requested columns may be explained (invented columns are dropped and flagged), "confirmed / verified / validated mapping" claims and claims of having run SQL are flagged, disagreements with the inferred mapping and open questions are surfaced. Accepted explanations are labelled `MANUALLY PROVIDED CLAUDE RESPONSE` and described as unverified.

## Limits

* Lineage is derived from SQL text: dynamic SQL, stored procedures, UDF bodies, `EXECUTE IMMEDIATE` and external orchestration are not understood.
* Unqualified columns need metadata to be resolved; without it they are uncertain.
* Names written without a database or schema need a configured default (or the source/target boxes) to have their metadata read; otherwise a warning says so.
* Validation queries and data-quality items are rule-generated prompts for review, not findings from data.
* Schedules, upstream systems and downstream consumers cannot be discovered from SQL or metadata and are stated as such.

Try it: `data/sample_sql/etl_load_fact_from_raw.sql` (target `ANALYTICS.FACT_CUSTOMER_ALERT`, sources `RAW.CUSTOMER_ALERT`, `RAW.CUSTOMER`, `RAW.PRODUCT`). A hand-written reply fixture for the handoff step is in `data/sample_responses/etl_documentation_test_fixture.md` (not Claude output).
