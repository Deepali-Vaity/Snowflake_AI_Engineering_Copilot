# Claude Handoff Center (Phase 3)

A reusable manual-handoff framework. **There is no API connection to Claude**: the app builds a prompt,
you copy it into your organisation's approved Claude Enterprise yourself, paste the reply back, and the
app validates it. Nothing is executed automatically, and the code path that handles responses cannot reach
Snowflake (a test enforces this).

## Using it

Sidebar -> **Claude Handoff Center** (or the "Open Claude Handoff Center" button on a module page).

1. **Select a workflow** (10 available, below).
2. **Enter the requirement** (plus workflow-specific inputs; text files can be uploaded where offered).
3. **Attach Snowflake metadata**: load it first in *Snowflake Explorer*, then pick source/target tables.
   Only structure is sent (names, types, nullability, evidence-labelled lineage), never row data.
   Manual notes are allowed and are labelled "not verified" in the prompt.
4. **Generate prompt** and review it (warnings appear for missing metadata or very long prompts).
5. **Copy Prompt** (button, the copy icon on the prompt box, or Download).
6. Follow the on-page instructions to open Claude Enterprise, paste, send, and copy the complete reply.
7. **Paste the response**; tick the origin box only if it truly came from Claude Enterprise.
8. **Validate Response**.
9. **Save Result** (blocked if the text changed after validation or contains credential-like text; saving
   a response with validation errors needs an explicit "save anyway" and is recorded).

History tab: every handoff with status, validation result, origin flag, SQL block count and tables.

## Workflows

`SQL_GENERATION`, `SQL_EXPLANATION`, `SQL_OPTIMIZATION`, `ETL_MAPPING`, `ETL_DOCUMENTATION`,
`DQ_INVESTIGATION`, `RCA`, `SQL_MIGRATION`, `TEST_GENERATION`, `LOG_ANALYSIS`
(templates: `src/copilot/services/handoff_templates.py`).

## Prompt structure (every workflow)

Ground rules and response contract (from `prompts/system_instructions.md`), then:
1 Persona, 2 Business context (editable default), 3 Task, 4 Input data (verbatim, fenced so user text cannot
break the prompt), 5 Source metadata, 6 Target metadata, 7 Technical constraints, 8 Expected format
(workflow-specific `## Result` contents), 9 Validation requirements.
The reply must start with the `HANDOFF-ID:` line, use `## Summary`, `## Result`, `## Assumptions`,
`## Risks and Validation` and end with `<<END-OF-RESPONSE>>`.

## Validation

| Check | Level |
|---|---|
| Handoff id missing or belongs to another request | error |
| Required section missing; end marker missing; unclosed code fence (truncation) | error |
| Reply is the prompt itself pasted back | error |
| Credential-like text in the response | error (and it can never be saved) |
| `sql` block does not parse as Snowflake SQL (SQLGlot) | error |
| Workflow needs SQL or a Markdown table and none is present | error |
| Block has several statements; DDL/DML without `-- REVIEW REQUIRED BEFORE EXECUTION`; non-SELECT where SELECT expected; untagged SQL; sections out of order | warning |
| Origin not confirmed | warning |

Statuses: `MISSING`, `INVALID`, `VALID_WITH_WARNINGS`, `VALID`. A reply wrapped whole in one code fence
(a common copy artefact) is unwrapped for validation; the saved copy keeps exactly what was pasted.

## Provenance

The page always shows **MANUALLY PROVIDED CLAUDE RESPONSE**. The app cannot verify authorship, so the origin
line says either "NOT confirmed (unverified pasted text)" or "the user confirmed ...". It never assumes.

## Artifacts and history

`outputs/handoffs/<handoff_id>/` (location set by `COPILOT_OUTPUTS_DIR`; git-ignored):

| File | When | Contents |
|---|---|---|
| `manifest.json` | at prompt creation | ids, workflow, status, hashes, table names, counts. **No requirement, prompt or response text.** |
| `prompt.md`, `response.md`, `sql/block_NN.sql` | on Save Result | exactly what was generated/pasted; SQL files start with a "manually provided, NOT EXECUTED" header |

Writes are atomic; handoff ids are validated so paths cannot escape the folder.

## Audit

Module `handoff_center`, operations `prompt_creation`, `response_submission`, `response_validation`,
`artifact_generation`: operation id, timestamp, status, duration and an error category only. No requirement,
prompt, response, SQL or metadata text is logged (tests check this).

## Saving in two places (local and Snowflake)

**Save Result** always writes the local copy first (`outputs/handoffs/<id>/`). If *Also save a copy in
Snowflake* is ticked (default from `COPILOT_SAVE_TO_SNOWFLAKE`, true unless set to false), it then upserts
one row into `<SNOWFLAKE_DATABASE>.GOVERNANCE.HANDOFF_ARTIFACT` (prompt, response, SQL blocks as data,
validation status, origin flag, hashes, saved-by role).

- One-time setup: `python scripts/setup_snowflake.py --step 05 --execute` (run it as the role the app uses).
- This is the only place the app writes to Snowflake: one fixed `MERGE` statement with every value bound as
  a parameter, executed under the configured role only (`USE SECONDARY ROLES NONE`). Stored SQL is data
  (`"executed": false`) and is never run.
- A Snowflake failure (for example the table is missing) is shown with Snowflake's exact message and the
  fix; the local copy is unaffected, and the history shows `Snowflake copy: FAILED`.
- Saving the same handoff again updates the row (no duplicates). `99_reset_sample_objects.sql` never drops
  this table because it holds your work, not sample data.
- Query it yourself, for example:
  `SELECT HANDOFF_ID, WORKFLOW, VALIDATION_STATUS, ORIGIN_CONFIRMED, SAVED_AT FROM GOVERNANCE.HANDOFF_ARTIFACT ORDER BY SAVED_AT DESC;`

## Try it: SQL optimization walkthrough

Sample files: `data/sample_sql/slow_alerts_by_region.sql` (the slow query),
`data/sample_sql/slow_alerts_by_region_reference_rewrite.sql` (a human-written reference answer, verified to
return identical results on the sample data), and `data/sample_responses/sql_optimization_test_fixture.md`
(a hand-written test reply).

1. `streamlit run app.py`.
2. **Snowflake Explorer**: database `COPILOT_SAMPLE_DB`, press *Load metadata*.
3. **Claude Handoff Center**: workflow *SQL optimization*, then enter:
   - **Requirement**: `Optimize this query for Snowflake without changing its results. Explain each change and give a query that proves the results are identical.`
   - **SQL to optimize**: upload `slow_alerts_by_region.sql` or paste its contents.
   - **Observed symptoms**: `Takes several seconds on a small sample; scans the whole alert table although only one month is needed.`
   - **Source tables**: `RAW.CUSTOMER_ALERT` and `RAW.CUSTOMER`. Target tables: none.
4. *Generate prompt*, then *Copy Prompt*, paste into Claude Enterprise, copy the full reply, paste it back,
   tick the origin box only if it came from Claude Enterprise, then *Validate Response* and *Save Result*.

What a good answer should contain: a range filter on `ALERT_TS` instead of `TO_CHAR(...)`, no `UPPER()` on
`SEVERITY`, the `IN (subquery)` folded into the join, explicit `JOIN` syntax, an equivalence check query, and
(a good sign) a remark that the sample data contains duplicate customers, so the join must not change row counts.

**Test the validator without Claude**: copy the fixture file, replace `PASTE-THE-HANDOFF-ID-FROM-YOUR-PROMPT-HERE`
with the handoff id shown on the page, paste, leave the origin box **unticked** (it is not Claude output), and
validate. Expected: `VALID_WITH_WARNINGS` (only "origin not confirmed"); tick the box and it shows `VALID`.
Pasting it unedited gives `INVALID` (handoff id mismatch); removing the last line gives a truncation error.

## Limits

- The Copy Prompt button uses the browser clipboard from an embedded frame. Some browsers or policies block
  that; the copy icon on the prompt box and the Download button always work. This could not be tested in a
  real browser during development (only in Streamlit's headless test harness).
- Validation checks structure and SQL syntax, not whether the SQL or the reasoning is correct. Review all
  output before use, and before sharing anything externally.
- Phase 1's `ClaudeService` is superseded by this framework and no longer used by the UI; it remains
  (tested) until removal is decided.
