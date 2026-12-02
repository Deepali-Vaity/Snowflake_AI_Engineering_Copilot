"""SQL review reply validation (sections A-H) and the review template."""
import pytest

from config.settings import PROJECT_ROOT
from copilot.services.handoff_templates import CONFIRM_TAG, REVIEW_DIMENSIONS, REVIEW_SEVERITIES, TEMPLATES
from copilot.services.prompt_builder import PromptBuilder
from copilot.services.prompt_service import END_MARKER, PromptError, PromptService
from copilot.services.response_validator import (
    STATUS_INVALID, STATUS_MISSING, STATUS_VALID, STATUS_WARNINGS, ResponseValidator,
)
from copilot.services.review_validator import ReviewValidator, split_sections, table_rows
from tests.review_fixtures import (
    CORRECTED, CORRECTED_STYLE_ONLY, ORIGINAL, make_prompt, review_reply,
)

BASE, REVIEW = ResponseValidator(), ReviewValidator()


def run(reply, prompt=None, original=ORIGINAL, origin=True):
    prompt = prompt or make_prompt()
    base = BASE.validate(prompt, reply, origin)
    return REVIEW.review(prompt, original, reply, base)


def codes(rep, level=None):
    return {i.code for i in rep.all_issues if level in (None, i.level)}


# --------------------------------------------------------------------- template
def test_review_prompt_contains_the_eleven_dimensions_and_the_return_format():
    p = make_prompt()
    t = p.text
    assert "Senior Snowflake SQL Developer and Data Engineering Reviewer" in t
    for n, dim in enumerate(REVIEW_DIMENSIONS, 1):
        assert f"{n}. {dim}" in t
    assert len(REVIEW_DIMENSIONS) == 11
    for line in ("### A. Original SQL", "### B. Issues identified", "### C. Severity", "### D. Explanation",
                 "### E. Corrected SQL", "### F. Assumptions", "### G. Validation queries", "### H. Test cases"):
        assert line in t
    for sev in REVIEW_SEVERITIES:
        assert sev in t


def test_review_prompt_states_the_two_guardrails_verbatim():
    t = make_prompt().text
    assert "Do not silently change business logic" in t
    assert "Do not claim that SQL was executed, tested or validated against Snowflake" in t
    assert CONFIRM_TAG in t and "Quote only results that appear in the supplied" in t
    assert END_MARKER in t


def test_review_inputs_are_recorded_and_the_sql_is_embedded_verbatim():
    p = make_prompt(supplied_evidence=True)
    assert set(p.supplied_inputs) == {"sql", "business_intent", "evidence"}
    assert "a.RESOLVED_TS = NULL" in p.text and "EXPLAIN: partitionsTotal=2" in p.text
    assert make_prompt().supplied_inputs == ("sql", "business_intent")          # evidence not supplied
    assert "evidence" not in make_prompt().supplied_inputs


def test_sql_is_required_for_a_review():
    builder = PromptBuilder(PromptService(PROJECT_ROOT / "prompts"))
    with pytest.raises(PromptError):
        builder.build("SQL_REVIEW", {"sql": "   ", "business_intent": "x"})
    assert "SQL_REVIEW" in TEMPLATES and TEMPLATES["SQL_REVIEW"].min_sql_blocks == 2


# ------------------------------------------------------------------- happy path
def test_complete_honest_review_is_valid_and_surfaces_what_needs_a_human():
    r = run(review_reply(make_prompt()))
    assert r.status == STATUS_VALID, [i.message for i in r.errors + r.warnings]
    assert set(r.sections) == set("ABCDEFGH")
    assert r.original_matches is True and r.corrected_sql.strip().startswith("SELECT c.REGION")
    assert [(i.issue_id, i.severity) for i in r.issues] == [("I-01", "High"), ("I-02", "Low")]
    assert r.severity_counts == {"Critical": 0, "High": 1, "Medium": 0, "Low": 1, "Info": 0}
    assert len(r.confirmations) == 1 and "unresolved alerts" in r.confirmations[0].lower()
    assert r.logic and r.logic.comparable and r.logic.result_affecting          # = NULL -> IS NULL detected
    assert r.needs_human_confirmation and len(r.validation_queries) == 1


def test_missing_reply_gives_missing_status():
    assert run("").status == STATUS_MISSING


# -------------------------------------------------------- sections and original SQL
@pytest.mark.parametrize("letter", list("ABCDEFGH"))
def test_each_missing_section_is_reported(letter):
    r = run(review_reply(make_prompt(), omit=(letter,)))
    assert any(i.code == "review_section_missing" and f"section {letter} " in i.message for i in r.errors)
    assert r.status == STATUS_INVALID


def test_original_sql_altered_by_the_reply_is_an_error():
    tampered = ORIGINAL.replace("a.RESOLVED_TS = NULL", "a.RESOLVED_TS IS NULL")
    r = run(review_reply(make_prompt(), original=tampered))
    assert r.original_matches is False and "original_modified" in codes(r, "error")


def test_original_sql_comparison_ignores_case_and_whitespace_only():
    messy = "select   c.region ,count(*) as n\nfrom raw.customer_alert a , raw.customer c\nwhere a.customer_id=c.customer_id and a.resolved_ts = null\ngroup by c.region order by n desc;"
    assert run(review_reply(make_prompt(), original=messy)).original_matches is True


def test_section_a_without_sql_is_an_error():
    reply = review_reply(make_prompt()).replace(f"```sql\n{ORIGINAL}\n```", "(see above)")
    assert "original_missing" in codes(run(reply), "error")


# ------------------------------------------------------ silent logic change (key rule)
def test_result_changing_fix_declared_as_such_raises_no_silent_change_warning():
    r = run(review_reply(make_prompt(), change_alters="Yes"))
    assert "silent_logic_change" not in codes(r) and "logic_changes" in codes(r, "info")


def test_result_changing_fix_declared_as_no_is_flagged_as_a_silent_change():
    r = run(review_reply(make_prompt(), change_alters="No"))
    w = [i for i in r.warnings if i.code == "silent_logic_change"]
    assert w and "can change results" in w[0].message and "IS NULL" in w[0].message
    assert r.status == STATUS_WARNINGS


def test_unsure_counts_as_declared():
    assert "silent_logic_change" not in codes(run(review_reply(make_prompt(), change_alters="Unsure")))


def test_result_affecting_change_without_a_confirmation_item_is_flagged():
    r = run(review_reply(make_prompt(), confirm=False))
    assert "no_confirmation_requested" in codes(r, "warning")


def test_style_only_fix_has_no_result_affecting_changes_and_needs_no_declaration():
    r = run(review_reply(make_prompt(), corrected=CORRECTED_STYLE_ONLY, change_alters="No", confirm=False))
    assert r.logic.comparable and r.logic.result_affecting == []
    assert not ({"silent_logic_change", "no_confirmation_requested"} & codes(r))


def test_dropping_a_filter_in_the_correction_is_caught():
    dropped = "SELECT c.REGION, COUNT(*) AS n\nFROM RAW.CUSTOMER_ALERT a\nJOIN RAW.CUSTOMER c ON a.CUSTOMER_ID = c.CUSTOMER_ID\nGROUP BY c.REGION\nORDER BY n DESC"
    r = run(review_reply(make_prompt(), corrected=dropped, change_alters="No"))
    assert any(c.area == "filter" and c.kind == "removed" for c in r.logic.changes)
    assert "silent_logic_change" in codes(r, "warning")


def test_unparsable_corrected_sql_is_reported_by_the_syntax_check_not_crashed():
    r = run(review_reply(make_prompt(), corrected="SELEC FROM"))
    assert "sql_syntax" in codes(r, "error") and r.logic is not None and r.logic.comparable is False
    assert "logic_not_comparable" in codes(r, "info")


# ------------------------------------------------------ severity / ids / G / H
def test_unknown_severity_words_are_flagged():
    r = run(review_reply(make_prompt(), severity_a="Catastrophic"))
    assert any(i.code == "bad_severity" and "I-01" in i.message for i in r.warnings)
    assert [i.severity for i in r.issues] == ["", "Low"]


def test_severity_is_case_insensitive_and_tolerates_bold():
    reply = review_reply(make_prompt(), severity_a="**critical**")
    assert run(reply).issues[0].severity == "Critical"


def test_issue_ids_must_be_consistent_across_b_c_d():
    reply = review_reply(make_prompt()).replace("| I-02 | Low | Style |", "| I-09 | Low | Style |")
    r = run(reply)
    assert any(i.code == "issue_id_mismatch" and "I-09" in i.message for i in r.warnings)
    reply2 = review_reply(make_prompt()).replace("**I-02**: implicit joins hide the join condition.", "")
    assert any(i.code == "issue_id_mismatch" and "Section D" in i.message for i in run(reply2).warnings)


def test_validation_queries_must_be_read_only_selects():
    r = run(review_reply(make_prompt(), validation_query="DELETE FROM RAW.CUSTOMER_ALERT WHERE 1=1"))
    assert any(i.code == "validation_query_not_select" for i in r.warnings)
    r2 = run(review_reply(make_prompt(), validation_query="SELECT 1; SELECT 2"))
    assert "validation_query_not_select" in codes(r2, "warning")


def test_no_validation_queries_or_tests_is_flagged_when_issues_exist():
    r = run(review_reply(make_prompt(), validation_query="", include_tests=False))
    assert {"no_validation_queries", "no_test_cases"} <= codes(r, "warning")


# ---------------------------------------------------------- execution claims
@pytest.mark.parametrize("claim", [
    "I ran this query in Snowflake and it returned 412 rows.",
    "The corrected SQL was tested against Snowflake successfully.",
    "I have validated the query on Snowflake.",
    "This query returns 1,204 rows.",
    "Snowflake confirmed the corrected query.",
])
def test_unsupported_execution_claims_are_flagged(claim):
    r = run(review_reply(make_prompt(), summary_extra=" " + claim))
    assert "unsupported_execution_claim" in codes(r, "warning")
    assert r.claims and r.status == STATUS_WARNINGS


@pytest.mark.parametrize("fine", [
    "I could not run this query; it has not been executed.",
    "You should run the validation queries in G before deploying.",
    "The query must be tested against Snowflake before release.",
    "I cannot execute SQL, so this is expected behaviour, not observed.",
    "Run query G1 to verify the row count.",
])
def test_hedged_or_negated_statements_are_not_flagged(fine):
    r = run(review_reply(make_prompt(), summary_extra=" " + fine))
    assert "unsupported_execution_claim" not in codes(r) and r.claims == ()


def test_claims_are_acceptable_context_when_the_user_supplied_actual_results():
    p = make_prompt(supplied_evidence=True)
    r = run(review_reply(p, summary_extra=" I ran this query and it returned 412 rows."), prompt=p)
    assert "unsupported_execution_claim" not in codes(r, "warning") and "claims_reference_evidence" in codes(r, "info")


def test_claims_inside_code_blocks_are_ignored():
    r = run(review_reply(make_prompt(), validation_query="SELECT 'I ran this and it was executed on Snowflake' AS note"))
    assert not r.claims


# ------------------------------------------------------------------ misc
def test_reply_wrapped_in_an_outer_fence_is_still_reviewed():
    reply = "```markdown\n" + review_reply(make_prompt()) + "\n```"
    assert run(reply).status == STATUS_VALID


def test_section_splitting_keeps_deeper_headings_inside_the_section():
    text = "### A. Original SQL\n```sql\nSELECT 1\n```\n#### notes\nmore\n### B. Issues\nx\n"
    s = split_sections(text)
    assert "notes" in s["A"].text and "more" in s["A"].text and "more" not in s["B"].text
    assert s["A"].sql_blocks == ("SELECT 1",)


def test_headings_inside_code_blocks_do_not_create_sections():
    text = "### A. Original SQL\n```sql\n-- ### B. fake heading\nSELECT 1\n```\n"
    assert set(split_sections(text)) == {"A"}


def test_table_rows_skip_header_and_separator_and_code_blocks():
    t = "| ID | Name |\n|---|---|\n| I-01 | a |\n| I-02 | b |\n```\n| X | Y |\n|---|---|\n| z | z |\n```\n"
    assert table_rows(t) == [["I-01", "a"], ["I-02", "b"]]


def test_validator_has_no_execution_or_ai_dependency():
    import inspect
    from copilot.services import review_validator, sql_logic_diff
    for mod in (review_validator, sql_logic_diff):
        src = inspect.getsource(mod)
        for banned in ("snowflake_service", "execute_select", ".execute(", "anthropic", "import requests", "https://"):
            assert banned not in src, (mod.__name__, banned)


def test_original_with_comments_and_semicolon_matches_a_reply_that_dropped_them():
    commented = "-- my query\n" + ORIGINAL.replace("FROM", "/* src */ FROM", 1) + ";  -- end"
    p = make_prompt(sql=commented)
    r = run(review_reply(p, original=ORIGINAL), prompt=p, original=commented)       # reply shows it without comments
    assert r.original_matches is True and r.status == STATUS_VALID
    r2 = run(review_reply(p, original=commented), prompt=p, original=ORIGINAL)       # reply KEPT the comments
    assert r2.original_matches is True


def test_real_edits_to_the_original_are_still_caught_despite_comment_tolerance():
    commented = "-- my query\n" + ORIGINAL + ";"
    p = make_prompt(sql=commented)
    r = run(review_reply(p, original=ORIGINAL.replace("RESOLVED_TS = NULL", "RESOLVED_TS IS NULL")), prompt=p, original=commented)
    assert r.original_matches is False and "original_modified" in codes(r, "error")
