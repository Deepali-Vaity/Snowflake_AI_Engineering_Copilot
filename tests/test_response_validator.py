"""Response parsing and validation for the Claude Handoff Center."""
import inspect

import pytest

from config.settings import PROJECT_ROOT
from copilot.services import response_validator
from copilot.services.prompt_builder import PromptBuilder
from copilot.services.prompt_service import PromptService
from copilot.services.response_validator import (
    LABEL, STATUS_INVALID, STATUS_MISSING, STATUS_VALID, STATUS_WARNINGS, ResponseValidator, parse_markdown,
)


@pytest.fixture(scope="module")
def builder():
    return PromptBuilder(PromptService(PROJECT_ROOT / "prompts"))


def prompt_for(builder, key="SQL_GENERATION", **extra):
    inputs = {"requirement": "x", **extra}
    return builder.build(key, inputs)


def make(prompt, sql="select 1", result_extra="", skip=(), end=True, hid=None):
    parts = [f"HANDOFF-ID: {hid or prompt.handoff_id}", ""]
    for s in ("Summary", "Result", "Assumptions", "Risks and Validation"):
        if s in skip:
            continue
        parts.append(f"## {s}")
        if s == "Result":
            if sql is not None:
                parts += ["```sql", sql, "```"]
            if result_extra:
                parts.append(result_extra)
        else:
            parts.append("text")
        parts.append("")
    if end:
        parts.append("<<END-OF-RESPONSE>>")
    return "\n".join(parts)


V = ResponseValidator()
codes = lambda rep, level=None: {i.code for i in rep.issues if level in (None, i.level)}


def test_valid_response_with_confirmed_origin_is_fully_valid(builder):
    p = prompt_for(builder)
    r = V.validate(p, make(p), origin_confirmed=True)
    assert r.status == STATUS_VALID and r.errors == [] and r.warnings == []
    assert r.sections == ("Summary", "Result", "Assumptions", "Risks and Validation")
    assert len(r.sql_blocks) == 1 and r.sql_blocks[0].select_only and r.sql_blocks[0].syntax_valid


def test_unconfirmed_origin_is_a_warning_and_never_assumed(builder):
    p = prompt_for(builder)
    r = V.validate(p, make(p), origin_confirmed=False)
    assert r.status == STATUS_WARNINGS and "origin_unconfirmed" in codes(r, "warning")
    assert r.origin_confirmed is False and "NOT confirmed" in r.origin_text
    assert r.label == LABEL == "MANUALLY PROVIDED CLAUDE RESPONSE"
    r2 = V.validate(p, make(p), origin_confirmed=True)
    assert "confirmed" in r2.origin_text and "NOT" not in r2.origin_text and r2.label == LABEL


@pytest.mark.parametrize("text", [None, "", "  \n\t"])
def test_missing_response(builder, text):
    r = V.validate(prompt_for(builder), text)
    assert r.status == STATUS_MISSING and "missing" in codes(r) and r.sql_blocks == ()


def test_wrong_and_absent_handoff_id(builder):
    p = prompt_for(builder)
    assert "handoff_id_mismatch" in codes(V.validate(p, make(p, hid="hand-000000000000")), "error")
    text = make(p).replace(f"HANDOFF-ID: {p.handoff_id}", "")
    assert "handoff_id_missing" in codes(V.validate(p, text), "error")


def test_missing_sections_and_truncation_detected(builder):
    p = prompt_for(builder)
    r = V.validate(p, make(p, skip=("Assumptions",), end=False))
    assert r.status == STATUS_INVALID
    assert {"section_missing", "end_marker_missing"} <= codes(r, "error")
    cut = make(p)[: make(p).index("## Assumptions")] + "```sql\nselect"
    r2 = V.validate(p, cut)
    assert {"unbalanced_fence", "end_marker_missing", "section_missing"} <= codes(r2, "error")


def test_free_text_reply_is_rejected(builder):
    r = V.validate(prompt_for(builder), "Sure! Here is some SQL: select 1")
    assert r.status == STATUS_INVALID and len(r.errors) >= 5


def test_invalid_sql_is_an_error_with_clear_message(builder):
    p = prompt_for(builder)
    r = V.validate(p, make(p, sql="SELEC * FROM"), origin_confirmed=True)
    assert r.status == STATUS_INVALID and "sql_syntax" in codes(r, "error")
    assert any("Syntax error" in i.message for i in r.errors) and r.sql_blocks[0].syntax_valid is False


def test_sql_validated_per_block_with_sqlglot(builder):
    p = prompt_for(builder, "SQL_OPTIMIZATION", sql="select 1")
    text = make(p).replace("<<END-OF-RESPONSE>>", "```sql\nselect a from t where\n```\n\n<<END-OF-RESPONSE>>")
    r = V.validate(p, text, origin_confirmed=True)
    assert [b.syntax_valid for b in r.sql_blocks] == [True, False]


def test_ddl_without_review_marker_warns_and_with_marker_does_not(builder):
    p = builder.build("TEST_GENERATION", {"requirement": "x"})          # a workflow that expects SELECT-only SQL
    bad = V.validate(p, make(p, sql="drop table t"), origin_confirmed=True)
    assert {"sql_no_review_marker", "sql_not_select"} <= codes(bad, "warning")
    assert bad.sql_blocks[0].select_only is False and bad.sql_blocks[0].category == "DDL"
    ok = V.validate(p, make(p, sql="-- REVIEW REQUIRED BEFORE EXECUTION\ndrop table t"), origin_confirmed=True)
    assert "sql_no_review_marker" not in codes(ok)


def test_sql_generation_may_legitimately_return_marked_dml(builder):
    p = prompt_for(builder)                                             # SQL_GENERATION
    r = V.validate(p, make(p, sql="-- REVIEW REQUIRED BEFORE EXECUTION\ninsert into t select 1"), origin_confirmed=True)
    assert "sql_not_select" not in codes(r) and "sql_no_review_marker" not in codes(r)
    unmarked = V.validate(p, make(p, sql="insert into t select 1"), origin_confirmed=True)
    assert "sql_no_review_marker" in codes(unmarked, "warning")         # the safety marker is still required


def test_multi_statement_block_warns(builder):
    p = prompt_for(builder)
    r = V.validate(p, make(p, sql="select 1; select 2"), origin_confirmed=True)
    assert "sql_multi" in codes(r, "warning") and r.sql_blocks[0].select_only is False


def test_required_sql_and_table_per_workflow(builder):
    p = prompt_for(builder, "SQL_GENERATION")
    assert "sql_required" in codes(V.validate(p, make(p, sql=None)), "error")
    log = builder.build("LOG_ANALYSIS", {"requirement": "r", "log_text": "ERROR"})
    assert V.validate(log, make(log, sql=None), origin_confirmed=True).status == STATUS_VALID
    etl = builder.build("ETL_MAPPING", {"requirement": "map"})
    assert "table_required" in codes(V.validate(etl, make(etl, sql=None)), "error")
    table = "| Target | Source |\n|---|---|\n| A | B |"
    assert V.validate(etl, make(etl, sql=None, result_extra=table), origin_confirmed=True).status == STATUS_VALID


def test_headings_and_tables_inside_code_blocks_do_not_count(builder):
    p = prompt_for(builder)
    text = make(p, skip=("Assumptions",)).replace(
        "<<END-OF-RESPONSE>>", "```text\n## Assumptions\n```\n\n<<END-OF-RESPONSE>>")
    assert "section_missing" in codes(V.validate(p, text), "error")
    parsed = parse_markdown("```text\n| a | b |\n|---|---|\n```")
    assert parsed.has_table is False


def test_untagged_sql_is_flagged_not_silently_validated(builder):
    p = prompt_for(builder)
    text = make(p).replace("<<END-OF-RESPONSE>>", "```\nselect 2\n```\n\n<<END-OF-RESPONSE>>")
    r = V.validate(p, text, origin_confirmed=True)
    assert "untagged_sql" in codes(r, "warning") and len(r.sql_blocks) == 1


def test_secrets_in_response_are_an_error_and_flagged(builder):
    p = prompt_for(builder)
    r = V.validate(p, make(p, result_extra="use password=Hunter2! to connect"), origin_confirmed=True)
    assert r.has_secret_issue and r.status == STATUS_INVALID
    assert all("Hunter2" not in i.message for i in r.issues)


def test_markdown_parser_handles_fences_headings_tables():
    md = "# T\n## Result\n| a | b |\n|---|---|\n| 1 | 2 |\n~~~sql\nselect 1\n~~~\n````text\n```\nnested\n```\n````\n"
    parsed = parse_markdown(md)
    assert [(h[0], h[1]) for h in parsed.headings] == [(1, "T"), (2, "Result")]
    assert parsed.has_table and parsed.fences_balanced
    assert [(b.lang, b.content) for b in parsed.code_blocks] == [
        ("sql", "select 1"), ("text", "```\nnested\n```")]


def test_report_records_hash_and_length_and_marks_nothing_executed(builder):
    p = prompt_for(builder)
    text = make(p)
    r = V.validate(p, text, origin_confirmed=True)
    import hashlib
    assert r.response_sha256 == hashlib.sha256(text.encode()).hexdigest() and r.chars == len(text)
    assert all(b.executed is False for b in r.sql_blocks)
    assert "not_executed" in codes(r, "info")


def test_validator_has_no_execution_or_snowflake_path():
    src = inspect.getsource(response_validator)
    for banned in ("snowflake_service", "execute_select", "connection(", ".execute(", "run_metadata_query"):
        assert banned not in src


def test_reply_wrapped_in_one_outer_code_fence_is_unwrapped_for_validation(builder):
    p = prompt_for(builder)
    wrapped = "```markdown\n" + make(p) + "\n```\n"
    r = V.validate(p, wrapped, origin_confirmed=True)
    assert r.status == STATUS_VALID and "outer_fence_removed" in codes(r, "info")
    import hashlib
    assert r.response_sha256 == hashlib.sha256(wrapped.encode()).hexdigest()   # hash of what was pasted


def test_pasting_the_prompt_back_is_called_out(builder):
    p = prompt_for(builder)
    r = V.validate(p, p.text, origin_confirmed=True)
    assert r.status == STATUS_INVALID and "prompt_echo" in codes(r, "error")


def test_windows_line_endings_are_accepted(builder):
    p = prompt_for(builder)
    assert V.validate(p, make(p).replace("\n", "\r\n"), origin_confirmed=True).status == STATUS_VALID
