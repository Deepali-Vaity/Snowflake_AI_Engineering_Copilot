"""Prompt templates for the Claude Handoff Center (manual handoff only; no AI is called).

Each workflow supplies the eight prompt sections the builder renders: persona, business context
(shared default, editable), task, input data (the ``inputs`` below), source and target metadata
(attached by the builder), technical constraints, expected format and validation requirements.
"""
from __future__ import annotations

from dataclasses import dataclass, field

DEFAULT_BUSINESS_CONTEXT = (
    "Automotive customer-alert analytics on Snowflake. Vehicle alerts (battery, brake, engine, tyre "
    "pressure, software, service due, charging) are raised for customers who own a vehicle model. Data "
    "flows RAW (source-shaped landing tables) -> STAGING (joins and cleansing) -> ANALYTICS (reporting "
    "facts), with a GOVERNANCE schema for data-quality registers and mappings. Unless the user says "
    "otherwise, treat all data as synthetic sample data."
)

COMMON_CONSTRAINTS = (
    "Target platform is Snowflake; use Snowflake SQL syntax and functions only.",
    "Use only the tables and columns listed in the metadata sections. If something you need is missing, "
    "list it under Assumptions instead of inventing it.",
    "Fully qualify objects as SCHEMA.TABLE (or DATABASE.SCHEMA.TABLE when the database is given).",
    "No Snowflake Cortex, external functions, UDF creation or other paid or account-level features.",
    "Prefer read-only SQL. Any DDL or DML must be isolated in its own code block that starts with the "
    "comment -- REVIEW REQUIRED BEFORE EXECUTION.",
    "Each SQL code block contains exactly one statement and is tagged ```sql.",
    "Do not request or repeat credentials, tokens or personal data.",
)

COMMON_VALIDATION = (
    "Every SQL statement must parse as valid Snowflake SQL; the application will check each ```sql block "
    "with a SQL parser.",
    "Reference only objects and columns present in the supplied metadata.",
    "State assumptions explicitly; never claim to have run, tested or measured anything.",
    "Keep the exact response structure below; responses missing the handoff id line, a required heading or "
    "the final end marker are rejected as truncated or malformed.",
)


REVIEW_DIMENSIONS = (
    "Syntax and compatibility", "Join correctness", "Duplicate record risk", "NULL handling",
    "Data type compatibility", "Filtering", "Aggregation", "Window functions", "Performance", "Maintainability",
    "Security",
)
REVIEW_SEVERITIES = ("Critical", "High", "Medium", "Low", "Info")
REVIEW_LETTERS = ("A", "B", "C", "D", "E", "F", "G", "H")
CONFIRM_TAG = "NEEDS CONFIRMATION"


@dataclass(frozen=True)
class InputSpec:
    name: str
    label: str
    required: bool = False
    multiline: bool = True
    help: str = ""
    allow_file: bool = False       # offer a text-file upload for this input


@dataclass(frozen=True)
class WorkflowTemplate:
    key: str
    title: str
    description: str
    persona: str
    task: str
    inputs: tuple
    result_format: tuple                 # bullet lines describing the contents of "## Result"
    constraints: tuple = ()              # in addition to COMMON_CONSTRAINTS
    validation: tuple = ()               # in addition to COMMON_VALIDATION
    needs_source_metadata: bool = True
    needs_target_metadata: bool = False
    min_sql_blocks: int = 0              # response must contain at least this many ```sql blocks
    requires_table: bool = False         # response must contain a Markdown table
    select_only_sql: bool = False        # SQL blocks are expected to be single SELECT statements
    extra: dict = field(default_factory=dict, compare=False)


REQ = InputSpec("requirement", "Requirement", required=True,
                help="What you need, in your own words. Do not paste credentials.")

TEMPLATES = {t.key: t for t in (
    WorkflowTemplate(
        key="SQL_GENERATION", title="SQL generation",
        description="Write Snowflake SQL that satisfies a business requirement, optionally from source to target.",
        persona="You are a senior Snowflake data engineer who writes clear, correct, performant SQL and "
                "explains design choices to analysts.",
        task="Write Snowflake SQL that satisfies the requirement, using only the supplied metadata. If existing "
             "SQL is supplied, modify or extend it instead of starting from scratch and say exactly what you "
             "changed. If a target table is described, produce the SQL that fills it from the source.",
        inputs=(REQ, InputSpec("existing_sql", "Existing SQL to modify or extend (optional)", allow_file=True),
                InputSpec("constraints", "Additional constraints (optional)",
                          help="For example: no CTEs, must run in under a minute, load only the last 30 days."),
                InputSpec("output_expectations", "Expected output columns / grain (optional)")),
        result_format=("A read-only preview SELECT in its own ```sql block (one statement) that shows the rows the "
                       "solution produces, so it can be reviewed before anything is written.",
                       "If a target table is given: the INSERT ... SELECT (or MERGE) with an explicit column "
                       "list in its own block starting with -- REVIEW REQUIRED BEFORE EXECUTION.",
                       "A short explanation of the approach: joins, filters, grain, null handling, cardinality "
                       "assumptions (state whether each join is one-to-one or one-to-many).",
                       "A mapping table (Target column | Source expression | Cast/NULL handling) when a target is given, "
                       "otherwise a table of source columns used (Table | Column | Purpose).",
                       "Type conversions you applied and why; columns left unmapped.",
                       "Performance notes (pruning, join order); state them as expectations, not measurements."),
        constraints=("When source and target structures are given, map columns explicitly by name, cast where the "
                     "types differ, and handle NULLs deliberately (COALESCE or filter), noting any NOT NULL target "
                     "column.",
                     "Do not assume a join key is unique unless the metadata declares it; say when a join could "
                     "multiply rows."),
        needs_target_metadata=False, min_sql_blocks=1),
    WorkflowTemplate(
        key="SQL_REVIEW", title="SQL review",
        description="Senior review of existing SQL across 11 dimensions, with corrected SQL, validation queries "
                    "and test cases. Does not silently change business logic.",
        persona="You are a Senior Snowflake SQL Developer and Data Engineering Reviewer.",
        task="Review the supplied SQL (and only that SQL). Evaluate it on these 11 dimensions, in this order: "
             + "; ".join(f"{i}. {d}" for i, d in enumerate(REVIEW_DIMENSIONS, 1)) + ". "
             "Base the review on the SQL, the supplied metadata and the supplied evidence. Do not silently change "
             "business logic, and identify every assumption that needs human confirmation.",
        inputs=(InputSpec("sql", "SQL to review", required=True, allow_file=True),
                InputSpec("business_intent", "What the query is supposed to do (business intent)",
                          help="Without this the reviewer must guess the intent; each guess becomes an assumption."),
                InputSpec("tool_findings", "Findings computed by this application (static analysis; edit or clear if you like)",
                          help="Deterministic checks, not AI and not Snowflake validation."),
                InputSpec("evidence", "Actual results you supply: EXPLAIN output, query results, error messages (optional)",
                          allow_file=True,
                          help="The reviewer may only claim results that appear here.")),
        result_format=(
            "### A. Original SQL: the supplied SQL reproduced EXACTLY, unchanged, in one ```sql block.",
            "### B. Issues identified: a Markdown table with columns ID | Dimension | Location | Issue. IDs are I-01, "
            "I-02, ... and the Dimension column uses exactly the dimension names listed in the task. If there are "
            "no issues, say so explicitly in this section.",
            "### C. Severity: a Markdown table ID | Severity | Why. Severity is exactly one of: "
            + ", ".join(REVIEW_SEVERITIES) + ".",
            "### D. Explanation: for each issue ID, why it is a problem and its impact. Separate facts (visible in the "
            "SQL, metadata or supplied evidence) from inference.",
            "### E. Corrected SQL: ONE ```sql block with the MINIMAL changes needed, followed by a change log table "
            "Change | Issue ID | Alters business logic? (Yes / No / Unsure). Any change that can alter which rows or "
            "values are returned must be marked Yes or Unsure.",
            f"### F. Assumptions: a list. Mark every assumption that needs a human decision with the exact words "
            f"{CONFIRM_TAG}.",
            "### G. Validation queries: read-only SELECT statements, each in its own ```sql block, that the reader can "
            "run to confirm or reject each issue and to compare the original and corrected results.",
            "### H. Test cases: a Markdown table ID | Scenario | Data condition | Expected result | Related issue."),
        constraints=(
            "Do not silently change business logic. If a fix changes what the query returns, state it in the change "
            f"log (Yes/Unsure) and add the assumption to section F marked {CONFIRM_TAG}.",
            "Do not claim that SQL was executed, tested or validated against Snowflake. You cannot run SQL. Quote "
            "only results that appear in the supplied 'Actual results' input; otherwise describe behaviour as "
            "expected, not observed.",
            "The 'Findings computed by this application' are deterministic static checks. You may confirm, dispute or "
            "extend them, but they are not evidence of Snowflake behaviour.",
            "Keep the corrected SQL as close to the original as possible; do not refactor for style unless it fixes "
            "an issue, and list pure style changes under Maintainability only."),
        validation=("Section A must match the supplied SQL exactly; the application compares them.",
                    "Every issue ID in B must appear in C and D.",
                    "The application compares the corrected SQL with the original and reports any change that can "
                    "alter results; your change log must agree with that comparison.",
                    "Every query in G must be a single read-only SELECT."),
        needs_source_metadata=True, needs_target_metadata=False, min_sql_blocks=2),
    WorkflowTemplate(
        key="SQL_EXPLANATION", title="SQL explanation",
        description="Explain what an existing query does, step by step.",
        persona="You are a Snowflake SQL mentor who explains queries precisely for engineers and analysts.",
        task="Explain the supplied SQL: purpose, data flow, each clause, and any risks or surprising behaviour.",
        inputs=(REQ, InputSpec("sql", "SQL to explain", required=True, allow_file=True)),
        result_format=("One-paragraph plain-language purpose.",
                       "Step-by-step walkthrough in execution order (FROM/JOIN, WHERE, GROUP BY, window, SELECT).",
                       "Output grain and row-count behaviour (fan-out, duplicates, null handling).",
                       "Potential defects or readability improvements, as suggestions only.")),
    WorkflowTemplate(
        key="SQL_OPTIMIZATION", title="SQL optimization",
        description="Propose an optimized rewrite using the query's AST-derived structure, table metadata and Snowflake "
                    "EXPLAIN output, without changing business logic and without inventing performance numbers.",
        persona="You are a Snowflake performance engineer focused on micro-partition pruning, join strategy, "
                "unnecessary work and warehouse cost, who also protects business logic.",
        task="Analyse the supplied SQL using ONLY the supplied structure, table metadata, EXPLAIN output and evidence, and "
             "propose an optimized query that returns the same result. Rank the findings, explain the reasoning, and say "
             "how the reader can MEASURE whether the rewrite helps.",
        inputs=(InputSpec("requirement", "Optimization goal", required=True,
                          help="For example: reduce data scanned, simplify, make it more readable, run faster on a small warehouse."),
                InputSpec("sql", "SQL to optimize", required=True, allow_file=True),
                InputSpec("business_constraints", "Business constraints (optional)",
                          help="Things the rewrite must preserve or respect: exact output columns, row semantics, "
                               "freshness, allowed objects, no DDL."),
                InputSpec("structure", "AST-derived structure (computed by this application)",
                          help="Counts and patterns found in the SQL text; nothing here was measured."),
                InputSpec("explain_output", "Snowflake EXPLAIN output (optional)", allow_file=True,
                          help="Compile-time plan figures from EXPLAIN, not measured execution."),
                InputSpec("measured_evidence", "Measured execution evidence (optional)", allow_file=True,
                          help="Real figures from Snowflake query history for runs you executed."),
                InputSpec("symptoms", "Observed symptoms (optional)")),
        result_format=(
            "### Findings: a Markdown table ID | Finding | Evidence | Expected effect. 'Evidence' cites the supplied structure, "
            "metadata, EXPLAIN output or measured evidence. 'Expected effect' is QUALITATIVE (for example 'may allow "
            "partition pruning'); it contains no numbers unless the number appears in the supplied evidence.",
            "### Optimized SQL: ONE ```sql block holding the complete optimized query (one statement).",
            "### Change log: a table Change | Finding ID | Alters results? (Yes / No / Unsure). Mark Yes or Unsure for "
            "anything that can change which rows or values are returned.",
            "### Equivalence: why the optimized query returns the same result, the cases where it might not, and every "
            "assumption that needs a human decision marked NEEDS CONFIRMATION.",
            "### Constraint check: for each supplied business constraint, how the optimized query satisfies it "
            "(or 'No constraints supplied').",
            "### How to measure: the exact steps to compare the two queries (EXPLAIN, runs with the result cache "
            "disabled, query history figures). No predicted numbers."),
        constraints=(
            "Preserve business logic exactly. Do not drop, add or change filters, joins, aggregations, projections or row "
            "counts unless you declare it in the change log and mark the assumption NEEDS CONFIRMATION.",
            "Do not fabricate performance numbers. Never state execution times, bytes scanned, partition counts, credit "
            "savings or percentage improvements unless that exact figure appears in the supplied EXPLAIN output or measured "
            "evidence; quote it and say where it came from. Otherwise describe effects qualitatively and as expectations.",
            "A structurally simpler query is not necessarily faster. Say what must be measured to find out.",
            "You cannot run SQL or see the data. Do not claim to have executed, tested or validated anything."),
        validation=("The application compares the optimized SQL with the original and lists changed filters, joins and "
                    "aggregations; your change log must agree.",
                    "Any numeric performance claim that is not in the supplied evidence is flagged as unsupported."),
        needs_source_metadata=True, min_sql_blocks=1),
    WorkflowTemplate(
        key="ETL_MAPPING", title="ETL source-to-target mapping",
        description="Produce a column-level source-to-target mapping with transformation rules.",
        persona="You are an ETL architect who documents precise, testable column-level mappings.",
        task="Create a source-to-target mapping from the source tables to the target table.",
        inputs=(REQ, InputSpec("business_rules", "Known business rules (optional)")),
        needs_target_metadata=True,
        result_format=("A Markdown table: Target column | Source table.column | Transformation rule | "
                       "Target type | Nullable | Notes. One row per target column.",
                       "Join logic between sources (keys, join type, cardinality assumptions).",
                       "Unmapped target columns and unused source columns, listed separately.",
                       "Optionally an INSERT ... SELECT in one ```sql block marked -- REVIEW REQUIRED BEFORE EXECUTION."),
        requires_table=True),
    WorkflowTemplate(
        key="ETL_DOCUMENTATION", title="ETL documentation",
        description="Explain complex transformation logic of an ETL/ELT statement for documentation, using the application's "
                    "inferred (not confirmed) source-to-target mapping and the real table metadata.",
        persona="You are a data engineering lead writing documentation for operations and audit readers. You separate what the "
                "SQL and metadata show from what you are assuming.",
        task="Explain, in business and technical terms, the transformation logic of the listed target columns of the supplied ETL "
             "SQL. Use ONLY the supplied SQL, mapping summary and table metadata. Do not rewrite the SQL.",
        inputs=(REQ, InputSpec("etl_code", "Transformation SQL", required=True, allow_file=True),
                InputSpec("mapping_summary", "Source-to-target mapping INFERRED by this application",
                          help="Computed from the SQL and Snowflake metadata. Inferred, not confirmed."),
                InputSpec("items_to_explain", "Target columns to explain (complex or uncertain)", required=True),
                InputSpec("existing_documentation", "Existing documentation (optional, unverified)", allow_file=True)),
        needs_target_metadata=True,
        result_format=(
            "### Transformation explanations: a Markdown table Target column | Business meaning | Logic in plain words | "
            "Confidence (High / Medium / Low) | Needs confirmation (Yes / No). One row per target column listed under "
            "'Target columns to explain'; use the exact target column names. Do not add rows for other columns.",
            "### Open questions: a bullet list of facts a person must confirm (business rules, NULL handling, intended grain). "
            "Mark each NEEDS CONFIRMATION.",
            "### Edge cases and data quality risks: a bullet list tied to specific columns, joins or filters in the SQL.",
            "### Disagreements: any place where your reading of the SQL differs from the supplied inferred mapping, or 'None'."),
        constraints=(
            "The supplied mapping is INFERRED, not confirmed. Never describe any mapping as confirmed, verified or validated.",
            "Do not invent source or target columns, tables, business rules or systems. If the SQL does not show a reason for a "
            "rule, say 'not stated in the SQL' and list it under Open questions.",
            "Every assumption must be marked NEEDS CONFIRMATION.",
            "You cannot run SQL or see data. Do not claim to have executed, tested or validated anything."),
        validation=("Every row of the explanations table must name a target column from the supplied list.",
                    "Statements that a mapping is confirmed, or that SQL was run, are flagged by the application."),
        requires_table=True),
    WorkflowTemplate(
        key="DQ_INVESTIGATION", title="Data quality investigation",
        description="Design data-quality checks and queries to investigate a suspected issue.",
        persona="You are a data quality engineer who turns vague symptoms into precise, testable checks.",
        task="Investigate the described data-quality concern and propose checks to detect and size it.",
        inputs=(REQ, InputSpec("observed_issue", "Observed issue or symptom", required=True),
                InputSpec("rules", "Known data rules / expectations (optional)")),
        needs_target_metadata=True,
        result_format=("Restated problem and the data-quality dimensions involved (completeness, uniqueness, "
                       "validity, consistency, timeliness, referential integrity).",
                       "A table of checks: Check | Table.column | Rule | Severity.",
                       "One SELECT-only ```sql block per check, each returning a violation count and a few sample keys.",
                       "How to interpret results and what to look at next."),
        constraints=("Investigation queries must be read-only SELECT statements.",),
        min_sql_blocks=1, select_only_sql=True),
    WorkflowTemplate(
        key="RCA", title="Root cause analysis",
        description="Rank root-cause hypotheses for an incident and say how to confirm each.",
        persona="You are a principal data engineer leading a blameless root-cause analysis.",
        task="Perform a root-cause analysis of the described incident using the metadata and evidence supplied.",
        inputs=(REQ, InputSpec("incident", "Incident description", required=True),
                InputSpec("evidence", "Evidence: query results, log excerpts, observations (optional)",
                          allow_file=True)),
        needs_target_metadata=True,
        result_format=("Timeline and impact as far as the evidence supports it.",
                       "Ranked hypotheses table: Hypothesis | Evidence for | Evidence against | Confidence.",
                       "One SELECT-only ```sql block per hypothesis that would confirm or reject it.",
                       "Recommended fix and prevention steps, separated from the confirmed facts.",
                       "What evidence is still missing."),
        constraints=("Separate facts from hypotheses. Never present a hypothesis as a confirmed cause.",),
        min_sql_blocks=1, select_only_sql=True),
    WorkflowTemplate(
        key="SQL_MIGRATION", title="SQL migration to Snowflake",
        description="Convert SQL from another dialect to Snowflake SQL.",
        persona="You are a database migration specialist experienced in moving workloads to Snowflake.",
        task="Convert the supplied SQL from the stated source dialect to equivalent Snowflake SQL.",
        inputs=(REQ, InputSpec("source_dialect", "Source dialect (for example Oracle, SQL Server, Teradata)",
                               required=True, multiline=False),
                InputSpec("source_sql", "Source SQL", required=True, allow_file=True)),
        needs_source_metadata=False, needs_target_metadata=True,
        result_format=("The converted SQL in one ```sql block per original statement.",
                       "A mapping table of constructs changed: Source construct | Snowflake equivalent | Risk.",
                       "Constructs with no direct equivalent and the manual follow-up required.",
                       "Behavioural differences to test (null handling, date and string semantics, implicit casts)."),
        min_sql_blocks=1),
    WorkflowTemplate(
        key="TEST_GENERATION", title="Test generation",
        description="Generate test cases and validation SQL for a table or transformation.",
        persona="You are a data test engineer who designs thorough, automatable tests for data pipelines.",
        task="Generate test cases and validation SQL for the object or transformation described.",
        inputs=(REQ, InputSpec("logic", "Transformation logic or object to test (optional)", allow_file=True)),
        needs_target_metadata=True,
        result_format=("Test plan table: ID | Category | Description | Expected result.",
                       "Categories covered: happy path, boundaries, nulls, duplicates, referential integrity, "
                       "reconciliation, regression.",
                       "One SELECT-only ```sql block per test that returns zero rows (or a count of 0) when it passes.",
                       "Test data needs and how to run the suite."),
        constraints=("Tests must be read-only SELECT statements that never modify data.",),
        min_sql_blocks=1, select_only_sql=True),
    WorkflowTemplate(
        key="LOG_ANALYSIS", title="Log analysis",
        description="Analyse pipeline or query logs for errors, causes and next steps.",
        persona="You are a site-reliability-minded data engineer who reads logs methodically.",
        task="Analyse the supplied log excerpt: identify errors, probable causes, a timeline and next steps.",
        inputs=(REQ, InputSpec("log_text", "Log excerpt", required=True, allow_file=True,
                               help="Remove credentials and personal data before pasting.")),
        needs_source_metadata=False,
        result_format=("Timeline of notable events, quoting only lines that appear in the log.",
                       "Errors grouped by cause with the exact message text.",
                       "Probable root causes with confidence, clearly marked as inference.",
                       "Recommended next steps, and which extra logs or queries would confirm the cause."),
        constraints=("Quote log lines verbatim; do not invent log content.",)),
)}

# Module page -> workflows it offers (used to pre-select a workflow in the Center).
MODULE_WORKFLOWS = {
    "sql_developer": "SQL_GENERATION",
    "sql_optimizer": "SQL_OPTIMIZATION",
    "etl_documentation": "ETL_DOCUMENTATION",
    "data_quality": "DQ_INVESTIGATION",
    "migration": "SQL_MIGRATION",
    "log_analyzer": "LOG_ANALYSIS",
    "test_generator": "TEST_GENERATION",
}


def get_template(key: str) -> WorkflowTemplate:
    try:
        return TEMPLATES[key]
    except KeyError:
        raise KeyError(f"Unknown workflow: {key!r}") from None


def workflow_keys() -> list:
    return list(TEMPLATES)
