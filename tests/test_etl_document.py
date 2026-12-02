"""Markdown document, Excel mapping (openpyxl), SQL reference and the generated validation queries / quality items."""
import io
import re

import pytest
from openpyxl import load_workbook

from copilot.services.etl_checks import ident, quality_items, validation_queries
from copilot.services.etl_document import (
    INFERENCE_NOTICE, EtlDocData, _doc_mentions, _xl, build_markdown, build_sql_reference, build_workbook,
)
from copilot.services.etl_lineage import analyze_script
from copilot.services.etl_mapping import REVIEW_CONFIRMED, build_mapping
from copilot.services.sql_validator import validate_sql
from tests.etl_fixtures import COLS, FACT_LOAD, TARGET
from tests.structures import all_structures, make

ST = all_structures()
NOW = "2026-12-01 10:00:00"


def data(sql=FACT_LOAD, structures=ST, **kw):
    script = analyze_script(sql, structures)
    model = script.statements[0]
    tgt = next((s for s in structures if model.target and s.qualified.upper().endswith(model.target.upper())), None)
    mp = build_mapping(model, structures, tgt)
    return EtlDocData(sql, model, mp, structures, NOW, tgt, other_statements=script.other, metadata_loaded_at="2026-12-01T09:59:00+00:00", **kw)


def section(md, n):
    return md.split(f"## {n}.")[1].split("\n## ")[0]


# ------------------------------------------------------------------------------------------ markdown
def test_all_twenty_sections_are_present_in_order():
    md = build_markdown(data(business_requirement="Load alert facts."))
    titles = re.findall(r"^## (\d+)\. (.+)$", md, re.M)
    assert [t for _, t in titles] == [
        "Business objective", "Technical objective", "Source systems", "Source tables", "Target tables", "Column mapping",
        "Transformation logic", "Join conditions", "Filtering conditions", "Primary keys", "Dependencies", "Data quality considerations",
        "Assumptions", "Deployment considerations", "Validation queries", "Data type mappings", "Business rules", "Error handling recommendations",
        "Testing requirements", "Evidence summary"]


def test_inference_notice_is_prominent_and_no_mapping_is_called_confirmed():
    md = build_markdown(data())
    assert f"> **{INFERENCE_NOTICE}**" in md
    mapping_part = section(md, 6)
    assert "INFERRED - DIRECT" in mapping_part and "Not reviewed" in mapping_part
    table_rows = [ln for ln in mapping_part.splitlines() if ln.startswith("| ")]
    assert len(table_rows) >= 19 and not any("Confirmed by reviewer" in ln for ln in table_rows)
    for line in md.splitlines():
        if re.search(r"\bconfirmed\b", line, re.I):
            assert re.search(r"not confirmed|are not confirmed|Only a row|NEEDS CONFIRMATION|does not make|confirmed by|Confirmed by|confirm", line, re.I), line


def test_business_objective_is_the_users_text_or_a_statement_that_none_was_given():
    assert "> Load alert facts for reporting." in section(build_markdown(data(business_requirement="Load alert facts for reporting.")), 1)
    none = section(build_markdown(data()), 1)
    assert "Not provided" in none and "does not infer" in none


def test_technical_objective_is_derived_from_the_sql():
    t = section(build_markdown(data()), 2)
    assert "INSERT statement that loads 18 column(s) into **ANALYTICS.FACT_CUSTOMER_ALERT**" in t
    assert "3 source table(s)" in t and "2 join(s)" in t and "1 filter condition(s)" in t


def test_source_and_target_tables_use_real_metadata():
    md = build_markdown(data())
    assert "| COPILOT_SAMPLE_DB.RAW.CUSTOMER_ALERT | BASE TABLE | A | 15,000 |" in section(md, 4)
    assert "| ANALYTICS.FACT_CUSTOMER_ALERT" in section(md, 5).upper() or "COPILOT_SAMPLE_DB.ANALYTICS.FACT_CUSTOMER_ALERT" in section(md, 5)
    assert "| BASE TABLE | n/a |" not in section(md, 5)
    assert "ALERT_ID" in section(md, 10) and "does not enforce" in section(md, 10)


def test_metadata_errors_are_shown_exactly():
    d = data(metadata_errors=(("RAW.GONE", "not_found", "Table does not exist or not authorized"),))
    assert "Metadata not loaded for RAW.GONE** (not_found): Table does not exist or not authorized" in section(build_markdown(d), 4)


def test_uncertain_mappings_are_listed_with_reasons_and_needs_confirmation():
    sql = f"INSERT INTO {TARGET} (CUSTOMER_ID) SELECT CUSTOMER_ID FROM RAW.CUSTOMER_ALERT a JOIN RAW.CUSTOMER c ON a.CUSTOMER_ID = c.CUSTOMER_ID"
    md = build_markdown(data(sql))
    part = md.split("### Uncertain mappings")[1].split("###")[0]
    assert "**CUSTOMER_ID**" in part and "several tables" in part and "NEEDS CONFIRMATION" in part
    assert "UNCERTAIN" in section(md, 6)
    clean = build_markdown(data()).split("### Uncertain mappings")[1].split("###")[0]
    assert "None were found by the parser. That does not make the mappings confirmed." in clean


def test_unmapped_target_columns_and_unused_source_columns_are_listed():
    md = build_markdown(data())
    assert "ALERT_KEY" in md.split("### Target columns not loaded")[1] and "LOAD_TS" in md.split("### Target columns not loaded")[1]
    assert "### Source columns not carried into the target" in md


def test_transformation_logic_lists_derived_columns_and_labels_explanations_unverified():
    d = data(explanations={"SEVERITY_RANK": "Ranks severity 4 to 1."}, explanation_origin="MANUALLY PROVIDED CLAUDE RESPONSE (handoff h; origin confirmed by the user)")
    part = section(build_markdown(d), 7)
    assert "**SEVERITY_RANK** (case; functions: CASE, UPPER)" in part
    assert "Supplied explanation (NOT verified): Ranks severity 4 to 1." in part and "MANUALLY PROVIDED CLAUDE RESPONSE" in part
    assert "**ALERT_ID**" not in part                                   # direct copies are not transformations


def test_join_and_filter_sections():
    md = build_markdown(data())
    assert "| LEFT | RAW.PRODUCT | P | c.PRODUCT_ID = p.PRODUCT_ID |" in section(md, 8)
    assert "| WHERE | NOT a.ALERT_ID IS NULL |" in section(md, 9)
    single = build_markdown(data(f"INSERT INTO {TARGET} (ALERT_ID) SELECT ALERT_ID FROM RAW.CUSTOMER_ALERT"))
    assert "No joins" in section(single, 8) and "No filters" in section(single, 9)


def test_dependencies_include_other_statements_and_unknowns():
    part = section(build_markdown(data()), 11)
    assert "Reads from: RAW.CUSTOMER_ALERT, RAW.CUSTOMER, RAW.PRODUCT" in part and "TRUNCATE: `TRUNCATE TABLE ANALYTICS.FACT_CUSTOMER_ALERT" in part
    assert "not discoverable" in part


def test_data_quality_items_cover_keys_joins_and_filters():
    items = quality_items(data().model, data().mapping, ST, data().target_structure)
    text = " ".join(i.text for i in items)
    assert "declares a primary key (ALERT_KEY)" in text and "on its declared primary key (CUSTOMER_ID)" in text
    assert any(i.area == "Filters" for i in items) and any(i.basis == "SQL + metadata" for i in items)


@pytest.mark.parametrize("sql,needle", [
    ("SELECT a.ALERT_ID FROM RAW.CUSTOMER_ALERT a, RAW.CUSTOMER c WHERE a.CUSTOMER_ID = c.CUSTOMER_ID", "Implicit comma join"),
    ("SELECT a.ALERT_ID FROM RAW.CUSTOMER_ALERT a CROSS JOIN RAW.CUSTOMER c", "CROSS JOIN"),
    ("SELECT a.ALERT_ID FROM RAW.CUSTOMER_ALERT a JOIN RAW.CUSTOMER c ON a.REGION_X = c.REGION", "not its declared primary key"),
    ("SELECT a.ALERT_ID FROM RAW.CUSTOMER_ALERT a LEFT JOIN RAW.CUSTOMER c ON a.CUSTOMER_ID = c.CUSTOMER_ID WHERE c.REGION = 'EMEA'", "behave like an INNER JOIN"),
    ("SELECT DISTINCT a.ALERT_ID FROM RAW.CUSTOMER_ALERT a", "SELECT DISTINCT"),
])
def test_quality_rules_fire(sql, needle):
    m = analyze_script(sql, ST).statements[0]
    items = quality_items(m, build_mapping(m, ST, None, ""), ST)
    assert any(needle in i.text for i in items), [i.text for i in items]


def test_left_join_with_is_null_filter_is_not_flagged():
    sql = "SELECT a.ALERT_ID FROM RAW.CUSTOMER_ALERT a LEFT JOIN RAW.CUSTOMER c ON a.CUSTOMER_ID = c.CUSTOMER_ID WHERE c.CUSTOMER_ID IS NULL"
    m = analyze_script(sql, ST).statements[0]
    assert not any("INNER JOIN" in i.text for i in quality_items(m, build_mapping(m, ST, None, ""), ST))


def test_deployment_considerations_depend_on_statement_kind():
    assert "not idempotent" in section(build_markdown(data()), 14) and "TRUNCATE/DELETE step" in section(build_markdown(data()), 14)
    no_reset = section(build_markdown(data(f"INSERT INTO {TARGET} (ALERT_ID) SELECT ALERT_ID FROM RAW.CUSTOMER_ALERT")), 14)
    assert "no TRUNCATE or DELETE was found" in no_reset
    merge = ("MERGE INTO ANALYTICS.FACT_CUSTOMER_ALERT t USING RAW.CUSTOMER_ALERT s ON t.ALERT_ID = s.ALERT_ID WHEN MATCHED THEN UPDATE SET t.STATUS = s.STATUS")
    assert "ERROR_ON_NONDETERMINISTIC_MERGE" in section(build_markdown(data(merge)), 14)
    ctas = section(build_markdown(data("CREATE OR REPLACE TABLE ANALYTICS.X AS SELECT ALERT_ID FROM RAW.CUSTOMER_ALERT")), 14)
    assert "re-creates the object" in ctas


def test_existing_documentation_is_appended_unverified_and_stale_names_are_flagged():
    d = data(existing_doc="Nightly load of ANALYTICS.FACT_CUSTOMER_ALERT from RAW.OLD_ALERTS and RAW.CUSTOMER_ALERT. See notes.md")
    md = build_markdown(d)
    app = md.split("## Appendix B.")[1]
    assert "not verified" in md.split("## Appendix B.")[1].split("\n")[0] and "RAW.OLD_ALERTS" in app and "notes.md" not in app.split("```text")[0]
    assert "RAW.CUSTOMER_ALERT" not in app.split("```text")[0]
    assert "Appendix B" not in build_markdown(data())


def test_doc_mentions_ignores_versions_and_file_names():
    assert _doc_mentions("v1.2.3 and notes.md and RAW.X", {"DB.RAW.CUSTOMER"}) == ["RAW.X"]


def test_reviewer_decision_appears_only_when_a_person_set_it():
    d = data()
    d.mapping.rows[0].review = REVIEW_CONFIRMED
    md = build_markdown(d)
    rows = [ln for ln in section(md, 6).splitlines() if ln.startswith("| ")]
    assert rows[1].startswith("| 1 | ALERT_ID |") and rows[1].rstrip().endswith("| Confirmed by reviewer |")
    assert sum(1 for ln in rows if ln.rstrip().endswith("| Confirmed by reviewer |")) == 1


def test_open_questions_and_assumptions():
    d = data(open_questions=("Should unknown severities be rejected? NEEDS CONFIRMATION",))
    md = build_markdown(d)
    assert "## Appendix A. Open questions" in md and "Should unknown severities" in md
    assert "Every mapping is inferred" in section(md, 13) and "Metadata was read from Snowflake at 2026-12-01T09:59" in section(md, 13)


# ----------------------------------------------------------------------------------------- validation queries
def test_every_generated_validation_query_is_a_single_read_only_select():
    qs = data().queries
    assert [q.key for q in qs][:3] == ["V1", "V2", "V3"] and len(qs) >= 5
    for q in qs:
        v = validate_sql(q.sql + ";")
        assert v.is_executable and v.category == "SELECT", (q.key, v.message)
        assert not re.search(r"\b(INSERT|UPDATE|DELETE|MERGE|DROP|TRUNCATE|CREATE|ALTER)\b", q.sql.upper())


def test_validation_queries_use_real_names_and_state_expectations():
    qs = {q.key: q for q in data().queries}
    assert "COPILOT_SAMPLE_DB.ANALYTICS.FACT_CUSTOMER_ALERT" in qs["V1"].sql and "source_rows_3" in qs["V1"].sql
    assert "This SQL does" in qs["V1"].expectation and "not by itself an error" in qs["V1"].expectation
    assert "GROUP BY ALERT_KEY HAVING COUNT(*) > 1" in qs["V2"].sql
    assert "SEVERITY_RANK_nulls" in qs["V3"].sql.replace('"', "")


def test_reconciliation_queries_need_a_loaded_key_from_a_single_source():
    keys = {q.key for q in data().queries}
    assert not any(q.title.startswith("Source keys") for q in data().queries)        # target PK is an identity column here
    tgt = make("ANALYTICS", "TGT", [("ALERT_ID", "NUMBER(12,0)", False), ("STATUS", "VARCHAR(15)", True)], pk=("ALERT_ID",))
    sql = "INSERT INTO ANALYTICS.TGT (ALERT_ID, STATUS) SELECT a.ALERT_ID, a.STATUS FROM RAW.CUSTOMER_ALERT a WHERE a.STATUS = 'OPEN'"
    qs = {q.title: q for q in data(sql, ST + [tgt]).queries}
    assert "Source keys missing from the target" in qs and "Pass-through column reconciliation" in qs
    assert "EQUAL_NULL" in qs["Pass-through column reconciliation"].sql and "NOT EXISTS" in qs["Source keys missing from the target"].sql
    assert "filters rows" in qs["Source keys missing from the target"].expectation
    assert any("Reconciliation" == i.area for i in data().quality)


def test_identifiers_are_quoted_only_when_needed():
    assert ident("ALERT_ID") == "ALERT_ID" and ident("Mixed Case") == '"Mixed Case"' and ident('a"b') == '"a""b"'


# ----------------------------------------------------------------------------------------------- excel
def wb_of(d):
    return load_workbook(io.BytesIO(build_workbook(d)))


def test_workbook_has_the_expected_sheets_and_mapping_columns():
    wb = wb_of(data())
    assert wb.sheetnames == ["README", "Mapping", "Uncertain", "Unmapped target", "Source not mapped", "Data type mappings", "Joins", "Filters", "Data quality", "Validation queries"]
    ws = wb["Mapping"]
    headers = [c.value for c in ws[1]]
    assert headers[:3] == ["#", "Target table", "Target column"] and "Certainty" in headers and "Reviewer decision" in headers
    assert ws.max_row == 19 and ws.freeze_panes == "A2" and ws.auto_filter.ref


def test_workbook_cells_match_the_mapping():
    ws = wb_of(data())["Mapping"]
    h = {c.value: i for i, c in enumerate(ws[1])}
    rows = {r[h["Target column"]].value: r for r in ws.iter_rows(min_row=2)}
    r = rows["SEVERITY_RANK"]
    assert r[h["Certainty"]].value == "INFERRED - DERIVED" and r[h["Source column(s)"]].value == "SEVERITY" and r[h["Target type"]].value == "NUMBER(1,0)"
    assert "CASE" in r[h["Transformation (SQL)"]].value and r[h["Complex"]].value == "Y" and r[h["Reviewer decision"]].value == "Not reviewed"
    assert rows["ALERT_ID"][h["Certainty"]].value == "INFERRED - DIRECT" and rows["ALERT_ID"][h["Target table"]].value == "ANALYTICS.FACT_CUSTOMER_ALERT"


def test_workbook_marks_uncertain_rows_and_lists_them():
    sql = f"INSERT INTO {TARGET} (CUSTOMER_ID) SELECT CUSTOMER_ID FROM RAW.CUSTOMER_ALERT a JOIN RAW.CUSTOMER c ON a.CUSTOMER_ID = c.CUSTOMER_ID"
    wb = wb_of(data(sql))
    row = wb["Mapping"][2]
    assert row[11].value == "UNCERTAIN" and row[11].fill.fgColor.rgb.endswith("FFE699")
    assert [c.value for c in wb["Uncertain"][2]][0] == "CUSTOMER_ID" and "several tables" in wb["Uncertain"][2][1].value


def test_workbook_readme_states_the_inference_notice_and_counts():
    ws = wb_of(data())["README"]
    cells = {ws.cell(row=i, column=1).value: ws.cell(row=i, column=2).value for i in range(1, ws.max_row + 1)}
    assert cells["IMPORTANT"] == INFERENCE_NOTICE and cells["UNCERTAIN"] in (0, "The parser could not be sure; a person must confirm (see 'Uncertainty reasons').")


def test_workbook_never_turns_text_into_a_formula():
    d = data(explanations={"ALERT_ID": '=HYPERLINK("http://x","click")', "STATUS": "+1+1", "REGION": "@SUM(1)"})
    ws = wb_of(d)["Mapping"]
    h = {c.value: i for i, c in enumerate(ws[1])}
    vals = {r[h["Target column"]].value: r[h["Manual explanation (not verified)"]] for r in ws.iter_rows(min_row=2)}
    assert vals["ALERT_ID"].value.startswith("=HYPERLINK") and vals["ALERT_ID"].data_type == "s" and vals["ALERT_ID"].data_type != "f"


def test_xl_helper_strips_control_characters_and_limits_length():
    assert _xl("a\x00b\x07c") == "abc" and len(_xl("x" * 40000)) == 32000 and _xl(None) == "" and _xl(True) == "Y" and _xl(5) == 5


def test_workbook_is_valid_for_a_large_mapping():
    cols = ", ".join(f"C{i} NUMBER" for i in range(300))
    names = ", ".join(f"C{i}" for i in range(300))
    from tests.structures import make as mk
    src = mk("RAW", "WIDE_S", [(f"C{i}", "NUMBER(10,0)", True) for i in range(300)])
    tgt = mk("ANALYTICS", "WIDE_T", [(f"C{i}", "NUMBER(10,0)", True) for i in range(300)])
    d = data(f"INSERT INTO ANALYTICS.WIDE_T ({names}) SELECT {names} FROM RAW.WIDE_S", ST + [src, tgt])
    assert wb_of(d)["Mapping"].max_row == 301


# ---------------------------------------------------------------------------------------------- sql reference
def test_sql_reference_contains_the_original_sql_verbatim_and_the_queries():
    d = data()
    ref = build_sql_reference(d)
    assert FACT_LOAD.strip() in ref and "exactly as supplied by the user" in ref
    assert "NOT executed" in ref and "-- V1. Row counts: source tables vs target" in ref and "-- V2." in ref
    assert "INFERRED" in ref and "not confirmed" in ref
    for q in d.queries:
        assert q.sql + ";" in ref


def test_sql_reference_adds_a_formatted_copy_only_when_it_is_verified():
    ref = build_sql_reference(data())
    assert "FORMATTED COPY" in ref
    broken = build_sql_reference(data(f"INSERT INTO {TARGET} (ALERT_ID) SELECT ALERT_ID FROM RAW.CUSTOMER_ALERT") )
    assert broken.count("-- ----- 1.") == 1


def test_reference_has_no_crlf_and_is_plain_text():
    assert "\r" not in build_sql_reference(data())


def test_data_type_mappings_use_metadata_and_flag_conversions():
    src = make("RAW", "SRC", [("K", "NUMBER(10,0)", False), ("TXT", "VARCHAR(100)", True), ("D", "VARCHAR(10)", True)])
    tgt = make("ANALYTICS", "TGT", [("K", "NUMBER(10,0)", False), ("TXT", "VARCHAR(20)", True), ("D", "DATE", True), ("N", "NUMBER(5,0)", True)])
    sql = "INSERT INTO ANALYTICS.TGT (K, TXT, D, N) SELECT K, TXT, D, CAST(K AS NUMBER(5,0)) FROM RAW.SRC"
    sec = section(build_markdown(data(sql, ST + [src, tgt])), 16)
    rows = {ln.split("|")[1].strip(): ln for ln in sec.splitlines() if ln.startswith("| ") and "---" not in ln}
    assert "none (same type)" in rows["K"] and "shorter than source VARCHAR(100)" in rows["TXT"] and "implicit conversion or narrowing" in rows["D"] and "explicit: CAST" in rows["N"]


def test_business_rules_come_only_from_the_sql_and_the_requirement_and_unknowns_are_listed():
    md = build_markdown(data(business_requirement="Rank alerts"))
    sec = section(md, 17)
    assert "Confirmed fact (user statement)" in sec and "Requirement as supplied: Rank alerts" in sec and "NOT a.ALERT_ID IS NULL" in sec and "LEFT join to RAW.PRODUCT" in sec
    assert "SEVERITY_RANK" in sec.split("**Unknown")[1] or "no ELSE" in sec.split("**Unknown")[1] or "None found" in sec
    assert "invented" in sec and "Rank alerts" not in section(build_markdown(data()), 17)


def test_error_handling_and_testing_sections_are_rule_based_and_say_nothing_was_run():
    md = build_markdown(data())
    err, tst = section(md, 18), section(md, 19)
    assert "restartable" in err and "not** derived from your environment" in err and "LEFT" not in err or "join match" in err
    assert "nothing here has been run" in tst.lower() and "Row count" in tst and "Regression" in tst and "ALERT_KEY" in tst


def test_evidence_summary_separates_the_four_classes_and_never_confirms_inferred_mappings():
    sec = section(build_markdown(data()), 20)
    for cls in ("Confirmed fact", "Inferred", "Unknown", "Assumption requiring validation"):
        assert f"| {cls} |" in sec
    assert "never refers to an inferred mapping" in sec and "not confirmed" in sec
