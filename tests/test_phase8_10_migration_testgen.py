"""Phase 8 (SQL migration) and Phase 10 (test case generator): conversions, warnings, parsing, export."""
import dataclasses
import io

import pytest
from openpyxl import load_workbook

from copilot.services.migration_engine import (
    DIALECTS, DRAFT_NOTICE, MANUAL, build_report, compare_versions, convert, extract_sql, reply_issues, validate_converted,
)
from copilot.services.safe_sql import is_read_only
from copilot.services.testgen_engine import (
    CATEGORIES, CLAUDE, FIELDS, HEAD, STATUSES, TestCase, generate, merge, parse_response, to_csv, to_xlsx,
)
from tests.scripted import DB, make_services
from tests.structures import all_structures

ST = all_structures()


def cats(m):
    return {(w.category, w.severity) for w in m.warnings}


def has(m, cat, sev=None):
    return any(w.category == cat and (sev is None or w.severity == sev) for w in m.warnings)


# =================================================================================== PHASE 8
@pytest.mark.parametrize("label,sql,needle", [
    ("SQL Server (T-SQL)", "SELECT TOP 5 id, name FROM dbo.customers ORDER BY id", "LIMIT 5"),
    ("MySQL", "SELECT `id`, `name` FROM `customers` LIMIT 5", '"id"'),
    ("PostgreSQL", "SELECT id::text AS s, now() AS t FROM customers", "CAST(id AS"),
    ("Oracle", "SELECT NVL(a, 0) AS a, SYSDATE AS d FROM dual", "COALESCE"),
])
def test_supported_dialects_transpile_to_snowflake_syntax(label, sql, needle):
    m = convert(sql, label)
    assert m.conversions and m.conversions[0].parse_ok and needle.upper() in m.converted_sql.upper() or needle in m.converted_sql
    assert validate_converted(m.converted_sql).syntax_ok


def test_exactly_four_source_dialects_are_offered():
    assert list(DIALECTS.values()) == ["oracle", "tsql", "mysql", "postgres"]
    with pytest.raises(ValueError):
        convert("SELECT 1", "Teradata")


def test_function_conversions_are_listed():
    m = convert("SELECT ISNULL(a, 0), GETDATE(), LEN(name) FROM t", "SQL Server (T-SQL)")
    assert m.function_map and any("ISNULL" in a.upper() for a, b in m.function_map)


def test_unknown_functions_are_reported_as_unsupported_not_silently_passed():
    m = convert("SELECT my_company_udf(a) FROM t", "Oracle")
    assert any("MY_COMPANY_UDF" in u.upper() and "passed through unchanged" in u for u in m.unsupported) and has(m, "UNSUPPORTED", MANUAL)


def test_unparseable_sql_is_a_manual_item_not_a_success():
    m = convert("SELECT a FROM t CONNECT BY PRIOR id = parent_id START WITH id = 1 ((", "Oracle")
    assert m.conversions[0].parse_ok is False and m.converted_sql == "" and has(m, "SYNTAX", MANUAL)


def test_empty_sql():
    assert has(convert("  ", "Oracle"), "SYNTAX", MANUAL)


@pytest.mark.parametrize("label,sql,cat", [
    ("Oracle", "SELECT * FROM t WHERE c = ''", "NULL_SEMANTICS"), ("Oracle", "SELECT a || b FROM t", "NULL_SEMANTICS"),
    ("SQL Server (T-SQL)", "SELECT ISNULL(a, 0) FROM t", "NULL_SEMANTICS"), ("SQL Server (T-SQL)", "SELECT a FROM t ORDER BY a", "NULL_SEMANTICS"),
    ("MySQL", "SELECT a FROM t ORDER BY a", "NULL_SEMANTICS"),
    ("SQL Server (T-SQL)", "SELECT GETDATE()", "DATE_TIME"), ("Oracle", "SELECT SYSDATE - 1 FROM dual", "DATE_TIME"), ("MySQL", "SELECT DATE_FORMAT(d, '%Y-%m') FROM t", "DATE_TIME"),
    ("PostgreSQL", "SELECT now() - interval '1 day'", "DATE_TIME"),
    ("SQL Server (T-SQL)", "SELECT a / b FROM t", "NUMERIC_PRECISION"), ("PostgreSQL", "SELECT a / b FROM t", "NUMERIC_PRECISION"),
    ("Oracle", "CREATE TABLE t (n NUMBER)", "NUMERIC_PRECISION"), ("SQL Server (T-SQL)", "SELECT CAST(a AS MONEY) FROM t", "NUMERIC_PRECISION"),
    ("MySQL", "SELECT * FROM t WHERE name = 'bob'", "STRING_COMPARISON"), ("SQL Server (T-SQL)", "SELECT * FROM t WHERE name LIKE 'b%'", "STRING_COMPARISON"),
    ("SQL Server (T-SQL)", "BEGIN TRAN; UPDATE t SET a = 1; COMMIT;", "TRANSACTION"), ("SQL Server (T-SQL)", "SELECT * FROM t WITH (NOLOCK)", "TRANSACTION"),
    ("PostgreSQL", "CREATE FUNCTION f() RETURNS int AS $$ BEGIN RETURN 1; END; $$ LANGUAGE plpgsql", "STORED_PROCEDURE"),
    ("Oracle", "CREATE OR REPLACE PROCEDURE p AS BEGIN NULL; END;", "STORED_PROCEDURE"),
    ("SQL Server (T-SQL)", "SELECT a INTO #tmp FROM t", "TEMP_TABLE"), ("MySQL", "CREATE TEMPORARY TABLE x (a INT)", "TEMP_TABLE"),
    ("PostgreSQL", 'SELECT "MixedCase" FROM "Orders"', "IDENTIFIER"),
    ("Oracle", "DROP TABLE t", "DDL_DML"), ("MySQL", "INSERT INTO t (a) VALUES (1) ON DUPLICATE KEY UPDATE a = 2", "UNSUPPORTED"),
])
def test_manual_review_warnings_are_raised_for_semantic_differences(label, sql, cat):
    assert has(convert(sql, label), cat), [(w.category, w.message[:50]) for w in convert(sql, label).warnings]


@pytest.mark.parametrize("label,sql,cat", [
    ("Oracle", "SELECT a + b FROM t WHERE c = 'x'", "NULL_SEMANTICS"),            # no '' literal, no ||
    ("SQL Server (T-SQL)", "SELECT a FROM t", "NULL_SEMANTICS"),                    # no ORDER BY / ISNULL
    ("Oracle", "SELECT a / b FROM t", "NUMERIC_PRECISION"),                         # Oracle '/' already returns decimals
    ("MySQL", "SELECT a / b FROM t", "NUMERIC_PRECISION"),
    ("PostgreSQL", "SELECT a FROM t WHERE b = 1", "STRING_COMPARISON"),
    ("Oracle", "SELECT a FROM t", "TRANSACTION"), ("Oracle", "SELECT a FROM t", "STORED_PROCEDURE"), ("Oracle", "SELECT a FROM t", "TEMP_TABLE"),
    ("Oracle", "SELECT a FROM t", "DDL_DML"),
])
def test_clean_sql_does_not_raise_unrelated_warnings(label, sql, cat):
    assert not has(convert(sql, label), cat)


def test_sql_in_comments_does_not_trigger_warnings():
    assert not has(convert("-- BEGIN TRAN COMMIT\nSELECT a FROM t /* NOLOCK '' */", "SQL Server (T-SQL)"), "TRANSACTION")


def test_dml_text_is_converted_but_flagged_never_executable():
    m = convert("INSERT INTO t (a) VALUES (1)", "MySQL")
    v = validate_converted(m.converted_sql)
    assert v.statements[0][2] == "INSERT" and v.statements[0][3] is False and has(m, "DDL_DML")


def test_validation_flags_legacy_leftovers_and_syntax_errors():
    assert validate_converted("SELECT TOP 5 a FROM t").leftovers == ["TOP 5"] or "TOP 5" in validate_converted("SELECT TOP 5 a FROM t").leftovers
    v = validate_converted("SELECT `a` FROM #tmp")
    assert "`" in v.leftovers and any("#tmp" in x for x in v.leftovers)
    bad = validate_converted("SELEC a FROM")
    assert not bad.syntax_ok and bad.statements[0][1] is False
    assert "syntax only" in validate_converted("SELECT 1").note or "checks syntax only" in validate_converted("SELECT 1").note


def test_extract_sql_prefers_the_converted_section():
    t = "## 1. Original SQL\n```sql\nSELECT TOP 1 a FROM t\n```\n## 2. Converted Snowflake SQL\n```sql\nSELECT a FROM t LIMIT 1\n```\n"
    assert extract_sql(t) == "SELECT a FROM t LIMIT 1" and extract_sql("```sql\nSELECT 2\n```") == "SELECT 2" and extract_sql("no code") == ""


@pytest.mark.parametrize("t,n", [("The migration was successfully migrated and is fully equivalent.", 1), ("I ran it against Snowflake and it validated.", 1), ("Review each warning before running.", 0)])
def test_reply_overclaims_are_flagged(t, n):
    assert len(reply_issues(t)) >= n and (len(reply_issues(t)) == 0) is (n == 0)


def test_compare_versions_reports_structural_differences_only_as_heuristic():
    c = compare_versions("SELECT a FROM t WHERE x = 1", "SELECT a FROM t WHERE x = 2")
    assert c["comparable"] and c["changes"]
    assert compare_versions("", "SELECT 1")["comparable"] is False


def test_report_never_claims_success_and_has_every_required_section():
    m = convert("SELECT TOP 5 ISNULL(a, '') FROM t ORDER BY a", "SQL Server (T-SQL)")
    md = build_report(m, "SELECT COALESCE(a, '') FROM t ORDER BY a LIMIT 5", validate_converted(m.converted_sql), compare_versions(m.converted_sql, "SELECT COALESCE(a, '') FROM t ORDER BY a LIMIT 5"),
                      ("Test data not supplied",), "2026-12-01")
    for h in ("## 1. Original SQL", "## 2. Converted SQL", "## 3. Converted SQL supplied manually", "## 4. Converted expressions", "## 5. Unsupported", "## 6. Manual changes required",
              "## 7. Semantic differences", "## 8. Validation results", "## 9. Assumptions"):
        assert h in md
    assert DRAFT_NOTICE in md and "Source dialect: SQL Server (T-SQL)" in md and "Target dialect: Snowflake SQL" in md and "not verified" in md
    assert "successfully migrated" not in md.lower() and "Test data not supplied" in md


def test_service_prompt_and_reply_flow(tmp_path):
    svc, _ = make_services(tmp_path)
    m = svc["migration"].convert("SELECT TOP 5 a FROM t ORDER BY a", "SQL Server (T-SQL)")
    p = svc["migration"].create_prompt(m, "Keep results identical")
    assert p.workflow_key == "SQL_MIGRATION" and "SQL Server (T-SQL)" in p.text and "SELECT TOP 5 a FROM t" in p.text and "UNVERIFIED" in p.text and "NULL ordering" in p.text
    reply = (f"HANDOFF-ID: {p.handoff_id}\n\n## Summary\nTEST FIXTURE.\n\n## Result\n### 2. Converted Snowflake SQL\n```sql\nSELECT a FROM t ORDER BY a NULLS FIRST LIMIT 5\n```\n"
             "| Source | Target |\n|---|---|\n| TOP 5 | LIMIT 5 |\n\n## Assumptions\n- none\n\n## Risks and Validation\n- Not executed.\n\n<<END-OF-RESPONSE>>\n")
    out = svc["migration"].check_reply(p, reply, True)
    assert out["sql"].startswith("SELECT a FROM t") and out["validation"].syntax_ok and out["issues"] == [] and out["base"].status != "INVALID"
    raw = (tmp_path / "audit" / "audit_log.jsonl").read_text(encoding="utf-8")
    assert "migration_convert" in raw and "TOP 5" not in raw


# ================================================================================== PHASE 10
FACT_SQL = ("INSERT INTO ANALYTICS.FACT_CUSTOMER_ALERT (ALERT_ID, SEVERITY_RANK, REGION) SELECT a.ALERT_ID, CASE a.SEVERITY WHEN 'HIGH' THEN 3 WHEN 'LOW' THEN 1 END, c.REGION "
            "FROM RAW.CUSTOMER_ALERT a LEFT JOIN RAW.CUSTOMER c ON a.CUSTOMER_ID = c.CUSTOMER_ID")
TGT = f"{DB}.ANALYTICS.FACT_CUSTOMER_ALERT"


def gen(**kw):
    base = dict(story="As a analyst I want alert ranks", criteria="- SEVERITY_RANK must be 3 for HIGH\n- Country must be populated\nMake it nicer", requirement="Rank alerts",
                structures=ST, target=TGT, sql=FACT_SQL)
    return generate(**{**base, **kw})


def test_all_ten_categories_are_produced_from_rich_inputs():
    from copilot.services.dq_engine import DqRule, NOT_NULL, MIN_MAX
    g = gen(rules=[DqRule("N1", NOT_NULL, f"{DB}.RAW.CUSTOMER_ALERT", "SEVERITY"), DqRule("M1", MIN_MAX, f"{DB}.RAW.CUSTOMER_ALERT", "ODOMETER_KM", {"min": 0, "max": 100})])
    assert {c.category for c in g.cases} == set(CATEGORIES)


def test_cases_are_never_run_and_have_no_actual_results():
    g = gen()
    assert g.cases and all(c.status == "NOT_RUN" and c.actual_result == "" for c in g.cases)
    assert [c.test_id for c in g.cases] == [f"TC-{i:03d}" for i in range(1, len(g.cases) + 1)] and all(c.source.startswith("RULE-GENERATED") for c in g.cases)


def test_every_validation_sql_is_a_read_only_select():
    g = gen()
    sqls = [c.validation_sql for c in g.cases if c.validation_sql]
    assert len(sqls) >= 6 and all(is_read_only(s) for s in sqls)


def test_case_branches_become_transformation_tests_with_expected_values_from_the_sql():
    g = gen()
    t = {c.scenario: c for c in g.cases if c.category == "Transformation"}
    assert any("'HIGH' gives 3" in k and c.expected_result == "SEVERITY_RANK = 3" for k, c in t.items())
    assert any("'LOW' gives 1" in k for k in t)
    nul = next(c for c in g.cases if c.category == "NULL" and "SEVERITY_RANK" in c.scenario)
    assert "no ELSE" in nul.notes or "CASE without ELSE" in nul.notes


def test_boundary_tests_use_metadata_limits():
    g = gen()
    text = " ".join(c.scenario for c in g.cases if c.category == "Boundary")
    assert "length 20 and 21" in text or "length 10 and 11" in text
    assert any("maximum 999999999999" in c.scenario for c in g.cases)         # NUMBER(12,0)


def test_duplicate_referential_and_failure_cases():
    g = gen()
    assert any(c.category == "Duplicate" and "primary key" in c.scenario for c in g.cases)
    assert any(c.category == "Referential integrity" and "LEFT JOIN" in c.scenario for c in g.cases)
    assert sum(1 for c in g.cases if c.category == "Failure handling") >= 4 and any(c.category == "Regression" and "Re-running" in c.scenario for c in g.cases)


def test_acceptance_criteria_become_positive_tests_and_vague_ones_are_flagged():
    g = gen()
    ac = [c for c in g.cases if c.scenario.startswith("AC-")]
    assert len(ac) == 3 and ac[0].expected_result == "SEVERITY_RANK must be 3 for HIGH" and ac[0].priority == "High"
    assert any("not measurable" in m and "Make it nicer" in m for m in g.missing_rules) and ac[2].notes


def test_missing_business_rules_are_listed_and_not_guessed():
    g = gen()
    assert any("expected result for values matching no CASE branch is not specified" in m for m in g.missing_rules)
    assert any("No performance SLA" in m for m in g.missing_rules) and any("No data quality rules" in m for m in g.missing_rules)
    bare = generate()
    assert any("No acceptance criteria" in m for m in bare.missing_rules) and any("No user story" in m for m in bare.missing_rules)
    assert all(c.status == "NOT_RUN" for c in bare.cases)


TABLE = """| Test ID | Scenario | Preconditions | Test data | Steps | Expected result | Validation SQL | Priority | Category |
|---|---|---|---|---|---|---|---|---|
| TC-101 | Orphan child key is rejected | parent empty | child key 999 | load | row rejected | `SELECT COUNT(*) FROM RAW.CUSTOMER_ALERT a WHERE NOT EXISTS (SELECT 1 FROM RAW.CUSTOMER c WHERE c.CUSTOMER_ID = a.CUSTOMER_ID)` | High | Referential integrity |
| TC-102 | Duplicate keys | two rows same id | id 1 twice | load | one row | SELECT ALERT_ID, COUNT(*) FROM RAW.CUSTOMER_ALERT GROUP BY ALERT_ID HAVING COUNT(*) > 1 | P2 | |
| TC-102 | Boundary on odometer | value 0 and -1 | 0, -1 | load | -1 rejected | DELETE FROM RAW.CUSTOMER_ALERT | low | Boundary |
|  | NULL region | region NULL | NULL | load | region NULL kept | n/a | | |
"""


def test_markdown_table_is_parsed_into_structured_records():
    r = parse_response(TABLE)
    c = {x.test_id: x for x in r.cases}
    assert len(r.cases) == 4 and c["TC-101"].category == "Referential integrity" and c["TC-101"].priority == "High" and c["TC-101"].validation_sql.startswith("SELECT COUNT(*)")
    assert c["TC-102"].priority == "Medium" and c["TC-102"].category == "Duplicate"                    # P2 -> Medium; category inferred
    assert all(x.status == "NOT_RUN" and x.actual_result == "" and x.source == CLAUDE for x in r.cases)


def test_parser_flags_duplicate_ids_missing_ids_missing_fields_and_unsafe_sql():
    r = parse_response(TABLE)
    text = " | ".join(r.issues)
    assert "Duplicate test id TC-102" in text and "assigned CL-004" in text and "not a read-only SELECT" in text and "priority missing" in text
    dup = next(x for x in r.cases if x.test_id.startswith("TC-102-dup"))
    assert dup.validation_sql == "" and "not runnable" in dup.notes                                    # the DELETE is kept as text only


def test_results_supplied_by_the_reply_are_ignored():
    t = ("| Test ID | Scenario | Expected result | Actual result | Status |\n|---|---|---|---|---|\n| TC-1 | Load works | 10 rows | 10 rows | PASS |\n"
         "| TC-2 | Dup keys | none | 3 dups | FAIL |\n\nAll tests passed.\n")
    r = parse_response(t)
    assert len(r.cases) == 2 and all(c.status == "NOT_RUN" and c.actual_result == "" for c in r.cases)
    assert any("never accepts execution results" in i for i in r.issues) and any("claims tests were run or passed" in i for i in r.issues)


def test_block_format_and_separate_sql_blocks_are_understood():
    t = ("### TC-201 Null handling\n- **Scenario:** NULL severity\n- **Preconditions:** row exists\n- **Test data:** SEVERITY = NULL\n- **Steps:** load\n- **Expected result:** rank NULL\n"
         "- **Priority:** High\n- **Category:** NULL\n\nSQL for TC-201:\n```sql\nSELECT COUNT(*) FROM ANALYTICS.FACT_CUSTOMER_ALERT WHERE SEVERITY_RANK IS NULL\n```\n")
    r = parse_response(t)
    assert len(r.cases) == 1 and r.cases[0].test_id == "TC-201" and r.cases[0].category == "NULL" and r.cases[0].validation_sql.startswith("SELECT COUNT(*)")


def test_unrecognisable_text_gives_a_helpful_issue():
    r = parse_response("Sure! Here are some thoughts about testing.")
    assert r.cases == [] and "Markdown table with the header" in r.issues[0]


def test_merge_keeps_every_case_with_unique_ids():
    a, b = gen().cases[:2], parse_response(TABLE).cases[:1]
    ids = [c.test_id for c in merge(a, b + [dataclasses.replace(b[0])])]
    assert len(ids) == len(set(ids)) == 4


def test_status_marking_is_a_human_action_and_round_trips_through_exports():
    cases = gen().cases[:3]
    cases[0] = dataclasses.replace(cases[0], status="PASS", actual_result="10 of 10 rows matched (my run)")
    cases[1] = dataclasses.replace(cases[1], status="BLOCKED")
    assert set(STATUSES) == {"NOT_RUN", "PASS", "FAIL", "BLOCKED"}
    rows = [r.split(",") for r in to_csv(cases).splitlines()]
    assert rows[0][:2] == ["Test case ID", "Test scenario"] and "PASS" in to_csv(cases) and to_csv(cases).count("NOT_RUN") == 1


def test_csv_has_the_required_fields_and_is_formula_safe():
    c = [TestCase("TC-1", "=HYPERLINK(\"http://x\")", expected_result="+1", notes="@SUM(1)")]
    out = to_csv(c)
    assert out.splitlines()[0].startswith("Test case ID,Test scenario,Preconditions,Test data,Execution steps,Expected result,Actual result,Status,Priority,Test category")
    assert "'=HYPERLINK" in out and "'+1" in out and "'@SUM(1)" in out and len(HEAD) == len(FIELDS)


def test_excel_export_has_status_dropdown_summary_and_missing_rules():
    g = gen()
    wb = load_workbook(io.BytesIO(to_xlsx(g.cases, g.missing_rules)))
    assert wb.sheetnames == ["Test cases", "Summary", "Missing business rules"]
    ws = wb["Test cases"]
    assert ws.max_row == len(g.cases) + 1 and [c.value for c in ws[1]][:3] == ["Test case ID", "Test scenario", "Preconditions"]
    dv = ws.data_validations.dataValidation[0]
    assert "NOT_RUN,PASS,FAIL,BLOCKED" in dv.formula1 and str(dv.sqref) == f"H2:H{len(g.cases) + 1}"
    assert wb["Missing business rules"].max_row == len(g.missing_rules) + 1 and all(ws.cell(row=2, column=8).data_type != "f" for _ in [0])


def test_service_prompt_contains_inputs_and_asks_for_the_table_format(tmp_path):
    svc, _ = make_services(tmp_path)
    g = svc["testgen"].generate(story="story text", criteria="crit one", requirement="req", structures=ST, target=TGT, sql=FACT_SQL, rules=[])
    p = svc["testgen"].create_prompt("story text", "crit one", "req", ST, TGT, FACT_SQL, [], g)
    assert p.workflow_key == "TEST_GENERATION" and "USER STORY" in p.text and "crit one" in p.text and "Test ID | Scenario" in p.text and "Missing business rules" in p.text
    assert "do not invent actual results" in p.text.lower() or "Do not invent actual results" in p.text
    reply = (f"HANDOFF-ID: {p.handoff_id}\n\n## Summary\nTEST FIXTURE.\n\n## Result\n{TABLE}\n```sql\nSELECT COUNT(*) FROM ANALYTICS.FACT_CUSTOMER_ALERT\n```\n\n## Assumptions\n- none\n\n## Risks and Validation\n- Not executed.\n\n<<END-OF-RESPONSE>>\n")
    base, pr = svc["testgen"].parse_reply(p, reply, True)
    assert len(pr.cases) == 4 and base.status != "INVALID"
