"""Hand-written SQL-review replies used as TEST FIXTURES (they are not Claude output)."""
from config.settings import PROJECT_ROOT
from copilot.services.prompt_builder import PromptBuilder
from copilot.services.prompt_service import PromptService

ORIGINAL = """SELECT c.REGION, COUNT(*) AS n
FROM RAW.CUSTOMER_ALERT a, RAW.CUSTOMER c
WHERE a.CUSTOMER_ID = c.CUSTOMER_ID AND a.RESOLVED_TS = NULL
GROUP BY c.REGION
ORDER BY n DESC"""

# Honest fix: = NULL -> IS NULL changes the result (from zero rows to the unresolved alerts), declared as such.
CORRECTED = """SELECT c.REGION, COUNT(*) AS n
FROM RAW.CUSTOMER_ALERT a
JOIN RAW.CUSTOMER c ON a.CUSTOMER_ID = c.CUSTOMER_ID
WHERE a.RESOLVED_TS IS NULL
GROUP BY c.REGION
ORDER BY n DESC"""

# Style-only fix: same logic (comma join -> explicit join), nothing result-affecting.
CORRECTED_STYLE_ONLY = """SELECT c.REGION, COUNT(*) AS n
FROM RAW.CUSTOMER_ALERT a
JOIN RAW.CUSTOMER c ON a.CUSTOMER_ID = c.CUSTOMER_ID
WHERE a.RESOLVED_TS = NULL
GROUP BY c.REGION
ORDER BY n DESC"""

VALIDATION_QUERY = ("SELECT COUNT(*) AS rows_with_null_resolved FROM RAW.CUSTOMER_ALERT WHERE RESOLVED_TS IS NULL")


def make_prompt(supplied_evidence: bool = False, sql: str = ORIGINAL):
    builder = PromptBuilder(PromptService(PROJECT_ROOT / "prompts"))
    inputs = {"sql": sql, "business_intent": "Count unresolved alerts by customer region"}
    if supplied_evidence:
        inputs["evidence"] = "EXPLAIN: partitionsTotal=2 partitionsAssigned=2"
    # fixed id: a reply built from one make_prompt() call must validate against another call's prompt
    return builder.build("SQL_REVIEW", inputs, handoff_id="hand-aaaaaaaaaaaa")


def review_reply(prompt, original=ORIGINAL, corrected=CORRECTED, change_alters="Yes", confirm=True, extra="",
                 omit=(), severity_a="High", validation_query=VALIDATION_QUERY, include_tests=True, summary_extra=""):
    parts = [f"HANDOFF-ID: {prompt.handoff_id}", "", "## Summary",
             "TEST FIXTURE (not Claude output). One Critical issue found." + summary_extra, "", "## Result", ""]
    sections = {
        "A": f"### A. Original SQL\n```sql\n{original}\n```\n",
        "B": ("### B. Issues identified\n| ID | Dimension | Location | Issue |\n|---|---|---|---|\n"
              "| I-01 | NULL handling | WHERE | `RESOLVED_TS = NULL` is never true |\n"
              "| I-02 | Join correctness | FROM | Comma join with the condition in WHERE |\n"),
        "C": (f"### C. Severity\n| ID | Severity | Why |\n|---|---|---|\n| I-01 | {severity_a} | Returns no rows |\n"
              "| I-02 | Low | Style |\n"),
        "D": ("### D. Explanation\n**I-01**: comparing with NULL yields NULL, so the filter removes every row.\n\n"
              "**I-02**: implicit joins hide the join condition.\n"),
        "E": (f"### E. Corrected SQL\n```sql\n{corrected}\n```\n\n| Change | Issue ID | Alters business logic? |\n"
              f"|---|---|---|\n| `= NULL` to `IS NULL` | I-01 | {change_alters} |\n| explicit JOIN | I-02 | No |\n"),
        "F": ("### F. Assumptions\n- The query is meant to count UNRESOLVED alerts"
              + (" (NEEDS CONFIRMATION)" if confirm else "") + "\n- RESOLVED_TS is NULL only for open alerts\n"),
        "G": f"### G. Validation queries\n```sql\n{validation_query}\n```\n" if validation_query else "### G. Validation queries\nNone.\n",
        "H": ("### H. Test cases\n| ID | Scenario | Data condition | Expected result | Related issue |\n|---|---|---|---|---|\n"
              "| T-01 | Open alert | RESOLVED_TS IS NULL | counted | I-01 |\n") if include_tests else "### H. Test cases\nNone.\n",
    }
    for letter in "ABCDEFGH":
        if letter not in omit:
            parts.append(sections[letter])
    parts += [extra, "## Assumptions", "- Intent: count unresolved alerts (NEEDS CONFIRMATION)", "",
              "## Risks and Validation", "- Not executed; see section G.", "", "<<END-OF-RESPONSE>>", ""]
    return "\n".join(parts)
