"""Optimization reply validation: the no-fabrication guarantees are the point."""
import pytest

from copilot.services.optimizer_validator import OptimizerReplyValidator, performance_claims, split_named_sections
from copilot.services.response_validator import STATUS_INVALID, STATUS_MISSING, STATUS_VALID, STATUS_WARNINGS, ResponseValidator
from tests.optimizer_fixtures import (
    EVIDENCE, OPT_ORIGINAL, OPT_REWRITE, OPT_STYLE_ONLY, make_prompt, optimization_reply,
)

BASE, OPT = ResponseValidator(), OptimizerReplyValidator()


def run(reply, prompt=None, original=OPT_ORIGINAL, origin=True):
    prompt = prompt or make_prompt()
    return OPT.check(prompt, original, reply, BASE.validate(prompt, reply, origin))


def codes(rep, level=None):
    return {i.code for i in rep.all_issues if level in (None, i.level)}


# -------------------------------------------------------------------- happy path
def test_honest_optimization_reply_is_accepted_and_the_optimized_sql_is_identified():
    r = run(optimization_reply(make_prompt()))
    assert r.status == STATUS_VALID, [i.message for i in r.errors + r.warnings]
    assert r.optimized_sql.strip() == OPT_REWRITE and r.candidates == (OPT_REWRITE,)
    assert set(r.sections) == {"Findings", "Optimized SQL", "Change log", "Equivalence", "Constraint check", "How to measure"}
    assert r.logic.comparable and r.logic.result_affecting and "logic_changes" in codes(r, "info")
    assert len(r.confirmations) == 2 and r.unsupported_performance_claims == () and r.execution_claims == ()


def test_style_only_rewrite_needs_no_declaration():
    r = run(optimization_reply(make_prompt(), optimized=OPT_STYLE_ONLY, change_alters="No", confirm=False))
    assert r.logic.result_affecting == [] and not ({"silent_logic_change", "no_confirmation_requested"} & codes(r))


def test_missing_reply():
    assert run("").status == STATUS_MISSING


# ----------------------------------------------------------- optimized SQL selection
def test_no_optimized_heading_but_one_block_is_used_with_a_warning():
    r = run(optimization_reply(make_prompt(), heading=False))
    assert r.optimized_sql.strip() == OPT_REWRITE and "optimized_heading_missing" in codes(r, "warning")


def test_no_heading_and_several_blocks_is_ambiguous():
    r = run(optimization_reply(make_prompt(), heading=False, extra_blocks=("SELECT 1",)))
    assert "optimized_ambiguous" in codes(r, "error") and r.optimized_sql == "" and len(r.candidates) == 2


def test_no_sql_at_all_is_an_error():
    reply = optimization_reply(make_prompt()).replace(f"```sql\n{OPT_REWRITE}\n```", "(no SQL)")
    r = run(reply)
    assert "optimized_missing" in codes(r, "error") and r.optimized_sql == ""


def test_several_blocks_in_the_optimized_section_use_the_first_and_warn():
    r = run(optimization_reply(make_prompt(), extra_blocks=("SELECT 2",)))
    assert r.optimized_sql.strip() == OPT_REWRITE and "optimized_multiple" in codes(r, "warning") and len(r.candidates) == 2


def test_identical_sql_is_noted():
    r = run(optimization_reply(make_prompt(), optimized=OPT_ORIGINAL.replace("SELECT", "select"), change_alters="No", confirm=False))
    assert "optimized_identical" in codes(r, "info")


def test_a_reply_wrapped_in_an_outer_fence_is_still_understood():
    r = run("```markdown\n" + optimization_reply(make_prompt()) + "\n```")
    assert r.optimized_sql.strip() == OPT_REWRITE and r.status == STATUS_VALID


# -------------------------------------------------------- silent logic change
def test_undeclared_result_affecting_change_is_flagged():
    r = run(optimization_reply(make_prompt(), change_alters="No", confirm=False))
    assert {"silent_logic_change", "no_confirmation_requested"} <= codes(r, "warning") and r.status == STATUS_WARNINGS


def test_declared_change_is_not_flagged_even_as_unsure():
    assert "silent_logic_change" not in codes(run(optimization_reply(make_prompt(), change_alters="Yes")))


# ------------------------------------------------- NO FABRICATED PERFORMANCE
@pytest.mark.parametrize("claim", [
    "This reduces the data scanned by 60%.",
    "The rewrite is 10x faster.",
    "It cuts the runtime from 12 seconds to 3 seconds.",
    "The query now runs in 2.5 seconds.",
    "It scans only 3 partitions instead of 40.",
    "This saves about 5 credits per day.",
    "Expected improvement of 35% less data read.",
])
def test_invented_performance_figures_are_flagged(claim):
    r = run(optimization_reply(make_prompt(), summary_extra=" " + claim))
    assert "unsupported_performance_claim" in codes(r, "warning"), claim
    assert r.unsupported_performance_claims and r.status == STATUS_WARNINGS


@pytest.mark.parametrize("fine", [
    "This may allow partition pruning on ALERT_TS.",
    "Removing the function from the filter can let Snowflake prune micro-partitions.",
    "I cannot say how many partitions this saves without measurements.",
    "For example, a 60% reduction would be nice but is not claimed here.",
    "Measure it: run both queries three times with the result cache disabled.",
])
def test_qualitative_or_disclaimed_statements_are_not_flagged(fine):
    r = run(optimization_reply(make_prompt(), summary_extra=" " + fine))
    assert "unsupported_performance_claim" not in codes(r) and r.unsupported_performance_claims == ()


def test_a_hedge_does_not_excuse_an_invented_number():
    r = run(optimization_reply(make_prompt(), summary_extra=" It should reduce scanning by about 70%."))
    assert "unsupported_performance_claim" in codes(r, "warning")


def test_figures_that_appear_in_the_supplied_evidence_are_accepted_as_quotes():
    p = make_prompt(explain=True)
    r = run(optimization_reply(p, summary_extra=" The plan scans 463872 bytes across 2 partitions."), prompt=p)
    assert "unsupported_performance_claim" not in codes(r, "warning")
    assert "performance_claims_quote_evidence" in codes(r, "info") and len(r.supported_performance_claims) == 1


def test_a_figure_NOT_in_the_evidence_is_still_flagged_even_when_other_evidence_exists():
    p = make_prompt(explain=True)
    r = run(optimization_reply(p, summary_extra=" It scans 999999 bytes."), prompt=p)
    assert "unsupported_performance_claim" in codes(r, "warning")


def test_performance_claims_inside_code_blocks_are_ignored():
    r = run(optimization_reply(make_prompt(), optimized=OPT_REWRITE + "\n-- reduces scan by 60%"))
    assert "unsupported_performance_claim" not in codes(r)


def test_performance_claims_helper_matches_numbers_by_value_not_formatting():
    un, sup = performance_claims("It scans 463,872 bytes.", "bytesAssigned=463872")
    assert sup and not un
    un2, _ = performance_claims("It scans 463,873 bytes.", "bytesAssigned=463872")
    assert un2


# ----------------------------------------------------------------- other claims
def test_claims_of_having_run_the_sql_are_flagged_unless_measured_evidence_was_supplied():
    r = run(optimization_reply(make_prompt(), summary_extra=" I ran both queries and they match."))
    assert "unsupported_execution_claim" in codes(r, "warning") and r.execution_claims
    p = make_prompt(measured=True)
    assert "unsupported_execution_claim" not in codes(run(optimization_reply(p, summary_extra=" I ran both queries and they match."), prompt=p))


def test_constraint_check_is_required_when_constraints_were_supplied():
    p = make_prompt(constraints=True)
    assert "constraint_check_missing" in codes(run(optimization_reply(p, constraint_section=False), prompt=p), "warning")
    assert "constraint_check_missing" in codes(run(optimization_reply(p, omit=("Constraint check",)), prompt=p), "warning")
    assert "constraint_check_missing" not in codes(run(optimization_reply(p), prompt=p))
    assert "constraint_check_missing" not in codes(run(optimization_reply(make_prompt(), constraint_section=False)))   # none supplied


def test_missing_sections_are_reported():
    r = run(optimization_reply(make_prompt(), omit=("Findings", "How to measure")))
    assert sum(1 for i in r.warnings if i.code == "section_missing_opt") == 2


def test_section_splitting_ignores_headings_inside_code_blocks():
    text = "### Findings\nx\n### Optimized SQL\n```sql\n-- ### Change log\nSELECT 1\n```\n"
    s = split_named_sections(text)
    assert set(s) == {"Findings", "Optimized SQL"}


def test_validator_has_no_execution_or_network_dependency():
    import inspect
    from copilot.services import optimizer_validator
    src = inspect.getsource(optimizer_validator)
    for banned in ("snowflake_service", "execute_select", ".execute(", "anthropic", "import requests", "https://"):
        assert banned not in src


# ---- the grounding check must not be satisfiable by accident (found by testing: short numbers appear everywhere)
def test_small_numbers_that_merely_occur_in_the_prompt_do_not_support_a_claim():
    p = make_prompt(explain=True)
    assert "12" in p.text and "5" in p.text and "3" in p.text           # the prompt is full of incidental digits
    r = run(optimization_reply(p, summary_extra=" It cuts the runtime from 12 seconds to 3 seconds."), prompt=p)
    assert "unsupported_performance_claim" in codes(r, "warning")


def test_numbers_must_match_as_whole_tokens_not_substrings():
    un, sup = performance_claims("It scans 4638 bytes.", "bytesAssigned=463872")       # 4638 is a substring of 463872
    assert un and not sup
    un2, sup2 = performance_claims("It scans 463872 bytes.", "bytesAssigned=463872")
    assert sup2 and not un2


def test_only_the_evidence_sections_of_the_prompt_count_as_support():
    from copilot.services.optimizer_validator import evidence_text
    p = make_prompt(explain=True, measured=True)
    ev = evidence_text(p.text)
    assert "463872" in ev and "812" in ev and "Persona" not in ev and "## 5." not in ev
    assert evidence_text(make_prompt().text) == ""
