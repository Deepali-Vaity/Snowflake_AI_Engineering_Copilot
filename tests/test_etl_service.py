"""ETL documentation workflow: metadata reads, prompt, reply validation, export and the no-AI / no-execution guarantees."""
import inspect
import re

import pytest

from copilot.services.audit_service import LOG_FILENAME
from copilot.services.etl_documentation_service import MODULE
from copilot.services.etl_mapping import REVIEW_CONFIRMED
from copilot.services.response_validator import STATUS_VALID, STATUS_WARNINGS
from copilot.services.sql_developer_service import TableRef
from tests.etl_fixtures import DB, FACT_LOAD, TARGET, build_etl, etl_reply, prepare_fact
from tests.structures import all_structures


def ops(audit):
    return [(r.operation_type, r.status, r.error_category) for r in audit.read_all() if r.module == MODULE]


# ------------------------------------------------------------------------------------------- prepare
def test_prepare_builds_the_mapping_from_real_metadata(tmp_path):
    svc, conn, audit = build_etl(tmp_path)
    ctx = prepare_fact(svc)
    assert sorted(s.name for s in ctx.structures) == ["CUSTOMER", "CUSTOMER_ALERT", "FACT_CUSTOMER_ALERT", "PRODUCT"]
    assert ctx.target_structure.name == "FACT_CUSTOMER_ALERT" and ctx.mapping.target_known and len(ctx.mapping.rows) == 18
    assert ctx.warnings == [] and ctx.metadata_errors == ()
    assert ("etl_prepare", "SUCCESS", "none") in ops(audit)


def test_only_metadata_statements_are_sent_to_snowflake_never_the_users_sql(tmp_path):
    svc, conn, _ = build_etl(tmp_path)
    prepare_fact(svc)
    assert conn.statements
    for s in conn.statements:
        up = s.upper()
        assert "INFORMATION_SCHEMA" in up or up.startswith(("SHOW PRIMARY KEYS", "USE SECONDARY ROLES")), s
        assert not re.match(r"\s*(INSERT|MERGE|TRUNCATE|DELETE|CREATE|DROP|UPDATE)", up) and "FACT_CUSTOMER_ALERT (" not in up


def test_without_metadata_nothing_is_sent_and_mappings_degrade_to_uncertain(tmp_path):
    svc, conn, _ = build_etl(tmp_path)
    ctx = prepare_fact(svc, load_metadata=False, sql="INSERT INTO ANALYTICS.T (X) SELECT CUSTOMER_ID FROM RAW.CUSTOMER_ALERT a JOIN RAW.CUSTOMER c ON a.K = c.K")
    assert conn.statements == [] and ctx.structures == [] and not ctx.mapping.target_known
    assert ctx.mapping.rows[0].uncertain


def test_metadata_failures_are_reported_exactly_and_do_not_stop_the_analysis(tmp_path):
    svc, _, audit = build_etl(tmp_path, structures=[s for s in all_structures() if s.name != "CUSTOMER"])
    ctx = prepare_fact(svc)
    assert [(n.split(".")[-1], cat) for n, cat, _ in ctx.metadata_errors] == [("CUSTOMER", ctx.metadata_errors[0][1])] and ctx.metadata_errors[0][2]
    region = next(r for r in ctx.mapping.rows if r.target_column == "REGION")
    assert region.source_columns == ("RAW.CUSTOMER.REGION",)          # qualified columns still resolve, named as written
    assert ("etl_prepare", "FAILURE", ctx.metadata_errors[0][1]) in ops(audit)
    from copilot.services.etl_document import build_markdown
    assert "Metadata not loaded for COPILOT_SAMPLE_DB.RAW.CUSTOMER" in build_markdown(svc.document_data(ctx))


def test_user_entered_tables_that_disagree_with_the_sql_are_warned_about(tmp_path):
    svc, _, _ = build_etl(tmp_path)
    ctx = prepare_fact(svc, source=TableRef(DB, "RAW", "PRODUCT"), target=TableRef(DB, "ANALYTICS", "OTHER_TABLE"))
    assert any("differs from the target you entered" in w for w in ctx.warnings)
    ctx2 = prepare_fact(svc, source=TableRef(DB, "RAW", "NOT_IN_SQL"))
    assert any("not referenced by the SQL" in w for w in ctx2.warnings)


def test_a_script_with_several_loads_documents_the_requested_one(tmp_path):
    svc, _, _ = build_etl(tmp_path)
    sql = ("INSERT INTO ANALYTICS.FACT_CUSTOMER_ALERT (ALERT_ID) SELECT ALERT_ID FROM RAW.CUSTOMER_ALERT; "
           "INSERT INTO RAW.PRODUCT (PRODUCT_ID) SELECT PRODUCT_ID FROM RAW.CUSTOMER")
    ctx = prepare_fact(svc, sql=sql, target=TableRef(DB, "RAW", "PRODUCT"), source=None)
    assert ctx.model.target.upper() == "RAW.PRODUCT" and any("2 data-loading statements" in w for w in ctx.warnings)


def test_unparseable_sql_gives_a_clear_error_and_no_mapping(tmp_path):
    svc, _, audit = build_etl(tmp_path)
    ctx = prepare_fact(svc, sql="TRUNCATE TABLE RAW.CUSTOMER", source=None, target=None)
    assert ctx.mapping is None and ctx.model is None and ctx.warnings and ("etl_prepare", "FAILURE", "input") in ops(audit)
    with pytest.raises(ValueError):
        svc.document_data(ctx)


# --------------------------------------------------------------------------------------------- prompt
def test_prompt_carries_sql_inferred_mapping_metadata_and_the_items(tmp_path):
    svc, _, audit = build_etl(tmp_path)
    ctx = prepare_fact(svc)
    p = svc.create_prompt(ctx, "Load alert facts for reporting.")
    t = p.text
    assert p.workflow_key == "ETL_DOCUMENTATION" and FACT_LOAD.split("\n")[1] in t
    assert "INFERRED by this application" in t and "Not confirmed" in t and "SEVERITY_RANK <-" in t
    assert "- SEVERITY_RANK" in t.split("Target columns to explain")[1] and "Load alert facts for reporting." in t
    assert "### COPILOT_SAMPLE_DB.RAW.CUSTOMER_ALERT" in t and "FACT_CUSTOMER_ALERT" in t
    assert "Never describe any mapping as confirmed" in t and "You cannot run SQL" in t
    assert {"requirement", "etl_code", "mapping_summary", "items_to_explain"} <= set(p.supplied_inputs)
    assert ("etl_prompt", "SUCCESS", "none") in ops(audit)


def test_prompt_is_refused_when_there_is_nothing_complex_to_explain(tmp_path):
    svc, _, _ = build_etl(tmp_path)
    ctx = prepare_fact(svc, sql=f"INSERT INTO {TARGET} (ALERT_ID, STATUS) SELECT a.ALERT_ID, a.STATUS FROM RAW.CUSTOMER_ALERT a")
    assert svc.items_to_explain(ctx) == []
    with pytest.raises(ValueError, match="nothing to ask"):
        svc.create_prompt(ctx, "x")
    assert svc.create_prompt(ctx, "x", ["STATUS"]).workflow_key == "ETL_DOCUMENTATION"


def test_credentials_in_the_inputs_are_blocked(tmp_path):
    svc, _, _ = build_etl(tmp_path)
    ctx = prepare_fact(svc)
    with pytest.raises(Exception):
        svc.create_prompt(ctx, "connect with password=Hunter2!")


# ---------------------------------------------------------------------------------------------- reply
def test_valid_reply_yields_explanations_but_confirms_nothing(tmp_path):
    svc, _, audit = build_etl(tmp_path)
    ctx = prepare_fact(svc)
    p = svc.create_prompt(ctx, "goal")
    r = svc.check_reply(p, ctx, etl_reply(p), origin_confirmed=True)
    assert r.status == STATUS_VALID, [i.message for i in r.errors + r.warnings]
    assert list(r.explanations) == ["SEVERITY_RANK"] and r.explanations["SEVERITY_RANK"].confidence == "High" and not r.explanations["SEVERITY_RANK"].needs_confirmation
    assert "CRITICAL to 4" in r.explanations["SEVERITY_RANK"].text and r.open_questions == ("Should unknown severities be rejected? NEEDS CONFIRMATION",)
    assert r.disagreements == () and r.confirmed_claims == () and ("etl_reply", "SUCCESS", "none") in ops(audit)


def test_invented_columns_are_dropped_and_flagged(tmp_path):
    svc, _, _ = build_etl(tmp_path)
    ctx = prepare_fact(svc)
    p = svc.create_prompt(ctx, "goal")
    r = svc.check_reply(p, ctx, etl_reply(p, extra_rows=("MADE_UP_COLUMN",)), True)
    assert "MADE_UP_COLUMN" not in r.explanations and r.unknown_columns == ("MADE_UP_COLUMN",)
    assert "unknown_column" in {i.code for i in r.warnings} and r.status == STATUS_WARNINGS


def test_requested_columns_that_were_skipped_are_flagged(tmp_path):
    svc, _, _ = build_etl(tmp_path)
    ctx = prepare_fact(svc)
    p = svc.create_prompt(ctx, "goal", ["SEVERITY_RANK", "IS_RESOLVED"])
    r = svc.check_reply(p, ctx, etl_reply(p), True, ["SEVERITY_RANK", "IS_RESOLVED"])
    assert r.missing_columns == ("IS_RESOLVED",) and "explanation_missing" in {i.code for i in r.warnings}


@pytest.mark.parametrize("claim", [
    "The mapping is confirmed against the data.", "All mappings have been verified.", "These are the confirmed mappings.",
    "I have verified the lineage.", "Mapping validated successfully.",
])
def test_claims_that_a_mapping_is_confirmed_are_flagged(tmp_path, claim):
    svc, _, _ = build_etl(tmp_path)
    ctx = prepare_fact(svc)
    p = svc.create_prompt(ctx, "goal")
    r = svc.check_reply(p, ctx, etl_reply(p, extra_text=" " + claim), True)
    assert "confirmed_mapping_claim" in {i.code for i in r.warnings} and r.confirmed_claims


@pytest.mark.parametrize("fine", [
    "The mapping is not confirmed and needs review.", "A person must confirm the mapping.", "Mappings are unconfirmed.",
    "Please confirm SEVERITY handling. NEEDS CONFIRMATION", "This should be verified by the data owner.",
])
def test_hedged_statements_are_not_flagged(tmp_path, fine):
    svc, _, _ = build_etl(tmp_path)
    ctx = prepare_fact(svc)
    p = svc.create_prompt(ctx, "goal")
    r = svc.check_reply(p, ctx, etl_reply(p, extra_text=" " + fine), True)
    assert "confirmed_mapping_claim" not in {i.code for i in r.all_issues}


def test_claims_of_execution_are_flagged(tmp_path):
    svc, _, _ = build_etl(tmp_path)
    ctx = prepare_fact(svc)
    p = svc.create_prompt(ctx, "goal")
    r = svc.check_reply(p, ctx, etl_reply(p, extra_text=" I ran the query and it returned 3 rows."), True)
    assert "unsupported_execution_claim" in {i.code for i in r.warnings} and r.execution_claims


def test_disagreements_and_missing_sections(tmp_path):
    svc, _, _ = build_etl(tmp_path)
    ctx = prepare_fact(svc)
    p = svc.create_prompt(ctx, "goal")
    r = svc.check_reply(p, ctx, etl_reply(p, disagreements="SEVERITY_RANK also depends on STATUS in my reading", omit=("Open questions",)), True)
    assert r.disagreements == ("SEVERITY_RANK also depends on STATUS in my reading",) and "disagreements" in {i.code for i in r.all_issues}
    assert "section_missing_etl" in {i.code for i in r.warnings}


def test_a_reply_for_another_prompt_or_empty_is_rejected(tmp_path):
    svc, _, _ = build_etl(tmp_path)
    ctx = prepare_fact(svc)
    p = svc.create_prompt(ctx, "goal")
    assert svc.check_reply(p, ctx, "", True).status == "MISSING"
    assert svc.check_reply(p, ctx, etl_reply(p).replace(p.handoff_id, "hand-zzzzzzzzzzzz"), True).status == "INVALID"


# --------------------------------------------------------------------------------------------- document
def test_decisions_and_explanations_are_applied_to_a_copy_only(tmp_path):
    svc, _, _ = build_etl(tmp_path)
    ctx = prepare_fact(svc)
    d = svc.document_data(ctx, {"ALERT_ID": REVIEW_CONFIRMED, "STATUS": "bogus"}, {"SEVERITY_RANK": "Ranks severity."}, "origin text", ("q?",))
    rows = {r.target_column: r for r in d.mapping.rows}
    assert rows["ALERT_ID"].review == REVIEW_CONFIRMED and rows["STATUS"].review == "Not reviewed"       # unknown values are ignored
    assert rows["SEVERITY_RANK"].explanation == "Ranks severity." and d.explanation_origin == "origin text" and d.open_questions == ("q?",)
    assert all(r.review == "Not reviewed" for r in ctx.mapping.rows)                                       # the analysis is untouched


def test_export_and_save_write_three_files_and_audit_holds_metadata_only(tmp_path):
    svc, _, audit = build_etl(tmp_path)
    ctx = prepare_fact(svc)
    d = svc.document_data(ctx)
    files = svc.export(d)
    assert set(files) == {"md", "xlsx", "sql"} and files["xlsx"][:2] == b"PK"
    paths = svc.save(d, tmp_path / "outputs")
    assert sorted(p.suffix for p in paths) == [".md", ".sql", ".xlsx"] and all(p.exists() and "documentation" in p.parts for p in paths)
    assert paths[0].read_text(encoding="utf-8").startswith("# ETL Technical Documentation")
    raw = (audit.audit_dir / LOG_FILENAME).read_text(encoding="utf-8")
    for leaked in ("CUSTOMER_ALERT", "SEVERITY", "Load alert facts", "TRUNCATE", "INSERT"):
        assert leaked not in raw
    assert ("etl_export", "SUCCESS", "none") in ops(audit) and ("etl_save", "SUCCESS", "none") in ops(audit)


def test_sensitive_text_in_the_inputs_is_warned_about(tmp_path):
    svc, _, _ = build_etl(tmp_path)
    ctx = prepare_fact(svc, existing="password=Hunter2! was used by the job")
    assert any("existing documentation" in w for w in svc.sensitive_warnings(ctx))
    assert svc.sensitive_warnings(prepare_fact(svc)) == []


# ------------------------------------------------------------------------------- structural guarantees
def test_no_ai_network_or_execution_dependencies_in_the_etl_modules():
    from copilot.services import (
        etl_checks, etl_document, etl_documentation_service, etl_lineage, etl_mapping, etl_reply_validator)
    for mod in (etl_checks, etl_document, etl_documentation_service, etl_lineage, etl_mapping, etl_reply_validator):
        src = inspect.getsource(mod)
        for banned in ("anthropic", "import requests", "urllib", "https://", "execute_select", ".execute(", "snowflake_service", "ACCOUNT_USAGE"):
            assert banned not in src, (mod.__name__, banned)


def test_the_service_never_calls_the_execution_path_for_the_users_sql(tmp_path):
    svc, conn, _ = build_etl(tmp_path)
    ctx = prepare_fact(svc)
    svc.document_data(ctx)
    p = svc.create_prompt(ctx, "goal")
    svc.check_reply(p, ctx, etl_reply(p), True)
    assert not any("TO_DATE(A.ALERT_TS)" in s.upper() for s in conn.statements)


def test_openpyxl_is_listed_in_requirements():
    from config.settings import PROJECT_ROOT
    assert "openpyxl" in (PROJECT_ROOT / "requirements.txt").read_text(encoding="utf-8")


def test_names_without_a_database_use_the_typed_source_or_target_database_and_otherwise_are_reported(tmp_path):
    svc, _, _ = build_etl(tmp_path)
    sql = "INSERT INTO ANALYTICS.FACT_CUSTOMER_ALERT (ALERT_ID) SELECT ALERT_ID FROM RAW.CUSTOMER_ALERT"
    typed = svc.prepare(sql, "", "", target=TableRef(DB, "ANALYTICS", "FACT_CUSTOMER_ALERT"))
    assert {s.name for s in typed.structures} == {"CUSTOMER_ALERT", "FACT_CUSTOMER_ALERT"} and typed.warnings == []
    bare = svc.prepare(sql, "", "")
    assert bare.structures == [] and any("Metadata was not read for" in w and "RAW.CUSTOMER_ALERT" in w for w in bare.warnings)
    assert bare.mapping is not None                       # the SQL is still analysed


def test_the_shipped_sample_reply_validates_once_its_id_is_replaced(tmp_path):
    from config.settings import PROJECT_ROOT
    svc, _, _ = build_etl(tmp_path)
    ctx = prepare_fact(svc)
    p = svc.create_prompt(ctx, "goal")
    text = (PROJECT_ROOT / "data" / "sample_responses" / "etl_documentation_test_fixture.md").read_text(encoding="utf-8")
    r = svc.check_reply(p, ctx, text.replace("REPLACE-WITH-THE-ID-FROM-YOUR-PROMPT", p.handoff_id), True)
    assert r.status == STATUS_VALID, [i.message for i in r.errors + r.warnings]
    assert list(r.explanations) == ["SEVERITY_RANK"]


@pytest.mark.parametrize("negated", ["Nothing was executed.", "No SQL was run or validated.", "None of the queries were executed."])
def test_negated_statements_about_execution_are_not_claims(tmp_path, negated):
    svc, _, _ = build_etl(tmp_path)
    ctx = prepare_fact(svc)
    p = svc.create_prompt(ctx, "goal")
    assert svc.check_reply(p, ctx, etl_reply(p, extra_text=" " + negated), True).execution_claims == ()
