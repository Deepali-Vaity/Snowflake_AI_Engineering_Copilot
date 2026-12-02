"""Hand-written SQL-optimization replies used as TEST FIXTURES (they are not Claude output)."""
from config.settings import PROJECT_ROOT
from copilot.services.prompt_builder import PromptBuilder
from copilot.services.prompt_service import PromptService

OPT_ORIGINAL = """SELECT c.REGION, COUNT(*) AS alerts
FROM RAW.CUSTOMER_ALERT a, RAW.CUSTOMER c
WHERE a.CUSTOMER_ID = c.CUSTOMER_ID
  AND TO_CHAR(a.ALERT_TS, 'YYYY-MM') = '2025-06'
  AND UPPER(a.SEVERITY) IN ('HIGH', 'CRITICAL')
GROUP BY c.REGION"""

# Rewrites the date filter as a range and drops UPPER(): a plausible optimization that CAN change results.
OPT_REWRITE = """SELECT c.REGION, COUNT(*) AS alerts
FROM RAW.CUSTOMER_ALERT a
JOIN RAW.CUSTOMER c ON a.CUSTOMER_ID = c.CUSTOMER_ID
WHERE a.ALERT_TS >= '2025-06-01'::TIMESTAMP_NTZ
  AND a.ALERT_TS <  '2025-07-01'::TIMESTAMP_NTZ
  AND a.SEVERITY IN ('HIGH', 'CRITICAL')
GROUP BY c.REGION"""

# Only join syntax changes: no result-affecting change.
OPT_STYLE_ONLY = """SELECT c.REGION, COUNT(*) AS alerts
FROM RAW.CUSTOMER_ALERT a
JOIN RAW.CUSTOMER c ON a.CUSTOMER_ID = c.CUSTOMER_ID
WHERE TO_CHAR(a.ALERT_TS, 'YYYY-MM') = '2025-06'
  AND UPPER(a.SEVERITY) IN ('HIGH', 'CRITICAL')
GROUP BY c.REGION"""

EVIDENCE = "EXPLAIN: partitionsTotal=2 partitionsAssigned=2 bytesAssigned=463872"


def make_prompt(constraints: bool = False, explain: bool = False, measured: bool = False, sql: str = OPT_ORIGINAL):
    builder = PromptBuilder(PromptService(PROJECT_ROOT / "prompts"))
    inputs = {"requirement": "Reduce the data scanned without changing results", "sql": sql}
    if constraints:
        inputs["business_constraints"] = "Output columns must stay REGION and ALERTS. No DDL."
    if explain:
        inputs["explain_output"] = EVIDENCE
    if measured:
        inputs["measured_evidence"] = "TOTAL_ELAPSED_TIME original=812 ms optimized=640 ms (3 runs, result cache off)"
    return builder.build("SQL_OPTIMIZATION", inputs, handoff_id="hand-bbbbbbbbbbbb")


def optimization_reply(prompt, optimized=OPT_REWRITE, change_alters="Unsure", confirm=True, summary_extra="", findings_extra="",
                       constraint_section=True, omit=(), heading=True, extra_blocks=()):
    parts = [f"HANDOFF-ID: {prompt.handoff_id}", "", "## Summary", "TEST FIXTURE (not Claude output)." + summary_extra, "",
             "## Result", ""]
    sections = {
        "Findings": ("### Findings\n| ID | Finding | Evidence | Expected effect |\n|---|---|---|---|\n"
                     "| F-01 | Function on filtered column | `TO_CHAR(a.ALERT_TS, ...)` in WHERE | May allow partition pruning |\n"
                     "| F-02 | Implicit comma join | FROM list | Clearer join condition |\n" + findings_extra),
        "Optimized SQL": (f"### Optimized SQL\n```sql\n{optimized}\n```\n" if heading else f"```sql\n{optimized}\n```\n")
        + "".join(f"\n```sql\n{b}\n```\n" for b in extra_blocks),
        "Change log": (f"### Change log\n| Change | Finding ID | Alters results? |\n|---|---|---|\n"
                       f"| date filter rewritten as a range | F-01 | {change_alters} |\n| explicit JOIN | F-02 | No |\n"),
        "Equivalence": ("### Equivalence\nThe range selects the same days as the TO_CHAR comparison."
                        + (" NEEDS CONFIRMATION: SEVERITY is stored upper-case, so UPPER() can be dropped.\n" if confirm else "\n")),
        "Constraint check": "### Constraint check\nOutput columns REGION and ALERTS are unchanged; no DDL.\n" if constraint_section
        else "### Constraint check\nNo constraints supplied.\n",
        "How to measure": ("### How to measure\n1. Run EXPLAIN on both queries.\n2. Run each several times with the result cache "
                           "disabled.\n3. Compare query history figures.\n"),
    }
    for name, body in sections.items():
        if name not in omit:
            parts.append(body)
    parts += ["", "## Assumptions", "- SEVERITY is stored in upper case" + (" (NEEDS CONFIRMATION)" if confirm else ""), "", "## Risks and Validation",
              "- Not executed.", "", "<<END-OF-RESPONSE>>", ""]
    return "\n".join(parts)
