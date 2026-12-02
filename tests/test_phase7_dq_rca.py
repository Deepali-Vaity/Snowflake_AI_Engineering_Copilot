"""Phase 7: DQ rules, generated SELECT-only SQL, execution against a scripted fake Snowflake, synthetic defects, RCA candidates and reports."""
import io
import re

import pytest
from openpyxl import load_workbook

from copilot.services.dq_engine import (
    ACCEPTED_VALUES, DATE_VALIDITY, ERROR, FAIL, MIN_MAX, NOT_NULL, PASS, REF_INTEGRITY, ROW_COUNT, RULE_TYPES, SKIPPED, SRC_TGT, UNIQUE, DqRule, DqStore,
    build_sql, results_csv, suggest_rules, validate_rule,
)
from copilot.services.rca_engine import CONFIRMED, DISCLAIMER, POTENTIAL, analyze, build_report, build_workbook, evidence_queries, prompt_inputs, reply_warnings
from copilot.services.safe_sql import is_read_only
from tests.scripted import DB, make_services
from tests.structures import all_structures, make

ST = all_structures()
T = f"{DB}.RAW.CUSTOMER_ALERT"
RULES = {
    NOT_NULL: DqRule("R1", NOT_NULL, T, "SEVERITY"), UNIQUE: DqRule("R2", UNIQUE, T, "ALERT_ID"),
    ACCEPTED_VALUES: DqRule("R3", ACCEPTED_VALUES, T, "SEVERITY", {"values": ["LOW", "MEDIUM", "HIGH", "CRITICAL"]}),
    REF_INTEGRITY: DqRule("R4", REF_INTEGRITY, T, "CUSTOMER_ID", {"ref_table": f"{DB}.RAW.CUSTOMER", "ref_column": "CUSTOMER_ID"}),
    MIN_MAX: DqRule("R5", MIN_MAX, T, "ODOMETER_KM", {"min": 0, "max": 1000000}),
    DATE_VALIDITY: DqRule("R6", DATE_VALIDITY, T, "ALERT_TS", {"min_date": "2020-01-01", "max_date": "2030-12-31", "allow_future": False}),
    ROW_COUNT: DqRule("R7", ROW_COUNT, f"{DB}.ANALYTICS.FACT_CUSTOMER_ALERT", "", {"source_table": T}),
    SRC_TGT: DqRule("R8", SRC_TGT, f"{DB}.ANALYTICS.FACT_CUSTOMER_ALERT", "", {"source_table": T, "key_columns": ["ALERT_ID"], "compare_columns": ["SEVERITY", "STATUS:STATUS"]}),
}


def counts(total, failed, **extra):
    return (("TOTAL_ROWS", "FAILED_ROWS", *[k.upper() for k in extra]), ((total, failed, *extra.values()),))


# ------------------------------------------------------------------------------------ rule validation and SQL
def test_all_eight_rule_types_exist_and_valid_rules_have_no_problems():
    assert set(RULE_TYPES) == set(RULES) and len(RULE_TYPES) == 8
    for r in RULES.values():
        assert validate_rule(r, ST) == [], r.rule_type


@pytest.mark.parametrize("rule,needle", [
    (DqRule("", NOT_NULL, T, "X"), "Rule id"), (DqRule("R", "NOPE", T, "X"), "Unknown rule type"), (DqRule("R", NOT_NULL, "T", "X"), "Table must be"),
    (DqRule("R", NOT_NULL, T, ""), "column is required"), (DqRule("R", NOT_NULL, T, "A,B"), "Only UNIQUE"), (DqRule("R", NOT_NULL, T, "x; DROP TABLE y"), "Invalid column"),
    (DqRule("R", NOT_NULL, T, "NOPE"), "not found in"), (DqRule("R", NOT_NULL, "RAW.CUSTOMER_ALERT;DROP", "SEVERITY"), "Table must be"),
    (DqRule("R", ACCEPTED_VALUES, T, "SEVERITY", {"values": []}), "1-200 values"), (DqRule("R", ACCEPTED_VALUES, T, "SEVERITY", {"values": ["a\nb"]}), "printable"),
    (DqRule("R", MIN_MAX, T, "ODOMETER_KM", {}), "minimum, a maximum"), (DqRule("R", MIN_MAX, T, "ODOMETER_KM", {"min": 5, "max": 1}), "must not be greater"),
    (DqRule("R", MIN_MAX, T, "ODOMETER_KM", {"min": "abc"}), "must be a number"), (DqRule("R", DATE_VALIDITY, T, "ALERT_TS", {"min_date": "yesterday"}), "YYYY-MM-DD"),
    (DqRule("R", REF_INTEGRITY, T, "CUSTOMER_ID", {}), "ref_table"), (DqRule("R", ROW_COUNT, T, "", {}), "source_table"),
    (DqRule("R", SRC_TGT, T, "", {"source_table": T}), "key_columns"), (DqRule("R", NOT_NULL, T, "SEVERITY", {"max_failure_pct": 150}), "max_failure_pct"),
])
def test_invalid_rules_are_rejected_with_a_reason(rule, needle):
    assert any(needle in p for p in validate_rule(rule, ST)), validate_rule(rule, ST)


def test_every_generated_query_is_a_single_read_only_select():
    for r in RULES.values():
        sq = build_sql(r, ST)
        assert is_read_only(sq.count_sql), (r.rule_type, sq.count_sql)
        for label, sql in sq.samples:
            assert is_read_only(sql), (r.rule_type, label)
            assert re.search(r"LIMIT \d+", sql)


def test_generated_sql_content():
    nn = build_sql(RULES[NOT_NULL], ST).count_sql
    assert nn == f"SELECT COUNT(*) AS total_rows, COUNT_IF(SEVERITY IS NULL) AS failed_rows FROM {T}"
    assert "GROUP BY ALERT_ID HAVING COUNT(*) > 1" in build_sql(RULES[UNIQUE], ST).count_sql
    assert "SEVERITY NOT IN ('LOW', 'MEDIUM', 'HIGH', 'CRITICAL')" in build_sql(RULES[ACCEPTED_VALUES], ST).count_sql
    assert "NOT EXISTS (SELECT 1 FROM COPILOT_SAMPLE_DB.RAW.CUSTOMER p WHERE p.CUSTOMER_ID = c.CUSTOMER_ID)" in build_sql(RULES[REF_INTEGRITY], ST).count_sql
    mm = build_sql(RULES[MIN_MAX], ST).count_sql
    assert "ODOMETER_KM < 0" in mm and "ODOMETER_KM > 1000000" in mm
    d = build_sql(RULES[DATE_VALIDITY], ST).count_sql
    assert "CAST(ALERT_TS AS DATE)" in d and "TRY_TO_DATE" not in d and "DATE '2020-01-01'" in d and "> CURRENT_DATE()" in d        # TIMESTAMP column: no text conversion
    assert "ABS((SELECT COUNT(*)" in build_sql(RULES[ROW_COUNT], ST).count_sql
    st = build_sql(RULES[SRC_TGT], ST).count_sql
    assert "EQUAL_NULL(s.ALERT_ID, t.ALERT_ID)" in st and "missing_in_target" in st and "mismatched" in st


def test_text_dates_use_to_varchar_and_an_explicit_format():
    r = DqRule("R", DATE_VALIDITY, T, "ALERT_TYPE", {"date_format": "DD/MM/YYYY"})
    sql = build_sql(r, ST).count_sql
    assert "TRY_TO_DATE(TO_VARCHAR(ALERT_TYPE), 'DD/MM/YYYY')" in sql


@pytest.mark.parametrize("evil", ["x'); DROP TABLE t; --", "a' OR '1'='1", "back\\slash'", "quote''twice"])
def test_literals_are_escaped_so_values_cannot_break_out(evil):
    r = DqRule("R", ACCEPTED_VALUES, T, "SEVERITY", {"values": [evil]})
    sql = build_sql(r, ST).count_sql
    assert is_read_only(sql) and "DROP TABLE" not in re.sub(r"'(?:[^'\\]|\\.|'')*'", "", sql)        # only inside a string literal


def test_numeric_accepted_values_are_not_quoted():
    r = DqRule("R", ACCEPTED_VALUES, T, "ODOMETER_KM", {"values": [1, 2, "3"]})
    assert "NOT IN (1, 2, 3)" in build_sql(r, ST).count_sql


def test_suggested_rules_come_from_metadata_only():
    s = suggest_rules(ST[3])                                     # FACT_CUSTOMER_ALERT
    ids = {r.rule_id for r in s}
    assert any(r.rule_type == UNIQUE and r.column == "ALERT_KEY" for r in s) and all(validate_rule(r, ST) == [] for r in s) and len(ids) == len(s)


# ------------------------------------------------------------------------------------------------ execution
def run(tmp_path, rules, results, **kw):
    svc, conn = make_services(tmp_path, results=results, **kw)
    return svc, conn, svc["dq"].engine.run(rules, ST)


def test_results_capture_every_required_field_from_actual_query_output(tmp_path):
    _, conn, r = run(tmp_path, [RULES[NOT_NULL]], {"COUNT_IF(SEVERITY IS NULL)": counts(15000, 120)})
    x = r.results[0]
    assert (x.rule_id, x.table, x.column, x.rule_type) == ("R1", T, "SEVERITY", NOT_NULL)
    assert (x.total_rows, x.failed_rows, x.passed_rows, x.failure_pct, x.status) == (15000, 120, 14880, 0.8, FAIL)
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T[\d:]+\+00:00", x.executed_at) and x.query_id
    assert set(x.row()) == {"rule_id", "table", "column", "rule_type", "total_rows", "failed_rows", "passed_rows", "failure_pct", "executed_at", "status", "query_id", "duration_ms", "message"}
    assert all(s.upper().startswith("SELECT") for s in conn.statements)


def test_pass_fail_tolerance_and_vacuous_pass(tmp_path):
    rules = [DqRule("A", NOT_NULL, T, "SEVERITY"), DqRule("B", NOT_NULL, T, "STATUS", {"max_failure_pct": 5}), DqRule("C", NOT_NULL, T, "ALERT_TYPE"), DqRule("D", NOT_NULL, T, "SOURCE_SYSTEM", {"max_failure_pct": 5})]
    _, _, r = run(tmp_path, rules, {"COUNT_IF(SEVERITY IS NULL)": counts(100, 0), "COUNT_IF(STATUS IS NULL)": counts(100, 5), "COUNT_IF(ALERT_TYPE IS NULL)": counts(0, 0),
                                    "COUNT_IF(SOURCE_SYSTEM IS NULL)": counts(100, 6)})
    st = {x.rule_id: x for x in r.results}
    assert [st[k].status for k in "ABCD"] == [PASS, PASS, PASS, FAIL]
    assert st["C"].failure_pct == 0.0 and "vacuous" in st["C"].message


def test_errors_are_errors_not_passes_and_keep_the_exact_message(tmp_path):
    class ProgrammingError(Exception):
        errno, msg = 2003, "SQL compilation error: Object 'RAW.CUSTOMER_ALERT' does not exist or not authorized."

    _, _, r = run(tmp_path, [RULES[NOT_NULL]], {}, fail_on={"COUNT_IF": ProgrammingError()})
    x = r.results[0]
    assert x.status == ERROR and x.total_rows is None and x.passed_rows is None and "does not exist or not authorized" in x.message


def test_unexpected_result_shape_is_an_error(tmp_path):
    _, _, r = run(tmp_path, [RULES[NOT_NULL]], {"COUNT_IF(SEVERITY IS NULL)": (("A",), ((1,),))})
    assert r.results[0].status == ERROR and "total_rows and failed_rows" in r.results[0].message


def test_invalid_and_duplicate_rules_are_skipped_without_querying(tmp_path):
    bad, dup = DqRule("BAD", NOT_NULL, T, "NOPE"), DqRule("R1", NOT_NULL, T, "STATUS")
    _, conn, r = run(tmp_path, [RULES[NOT_NULL], dup, bad], {"COUNT_IF(SEVERITY IS NULL)": counts(10, 0)})
    assert [x.status for x in r.results] == [PASS, SKIPPED, SKIPPED] and "Duplicate rule id" in r.results[1].message and "not found" in r.results[2].message
    assert sum(1 for s in conn.statements if "COUNT_IF" in s) == 1


def test_reconciliation_extras_are_kept(tmp_path):
    _, _, r = run(tmp_path, [RULES[ROW_COUNT]], {"ABS((SELECT COUNT(*)": counts(15000, 30, source_rows=15000, target_rows=14970)})
    x = r.results[0]
    assert x.status == FAIL and x.extra == {"source_rows": 15000, "target_rows": 14970}


def test_runs_are_stored_locally_and_reloadable(tmp_path):
    svc, _, r = run(tmp_path, [RULES[NOT_NULL]], {"COUNT_IF(SEVERITY IS NULL)": counts(10, 2)})
    store = DqStore(tmp_path / "out")
    assert store.list_runs() == [r.run_id]
    back = store.load(r.run_id)
    assert back.results[0].failed_rows == 2 and back.rules[0].rule_id == "R1"
    assert (tmp_path / "out" / "dq_results" / r.run_id / "results.csv").read_text(encoding="utf-8").startswith("rule_id,table,column")
    with pytest.raises(ValueError):
        store.load("../../etc")


def test_csv_is_formula_injection_safe(tmp_path):
    _, _, r = run(tmp_path, [DqRule("R1", NOT_NULL, T, "SEVERITY")], {"COUNT_IF(SEVERITY IS NULL)": counts(10, 2)})
    r.results[0].message = "=HYPERLINK(\"http://x\")"
    assert "'=HYPERLINK" in results_csv(r.results)


def test_audit_holds_no_sql_or_names(tmp_path):
    svc, _, r = run(tmp_path, [RULES[NOT_NULL]], {"COUNT_IF(SEVERITY IS NULL)": counts(10, 2)})
    raw = (tmp_path / "audit" / "audit_log.jsonl").read_text(encoding="utf-8")
    assert "dq_run" in raw and "SEVERITY" not in raw and "CUSTOMER_ALERT" not in raw


# ------------------------------------------------------------------------- samples and evidence collection
def test_samples_are_real_rows_from_a_limited_select(tmp_path):
    svc, conn, r = run(tmp_path, [RULES[ACCEPTED_VALUES]], {"COUNT_IF(SEVERITY IS NOT NULL": counts(100, 3), "GROUP BY SEVERITY ORDER BY": (("SEVERITY", "ROWS_WITH_VALUE"), (("high ", 2), ("Urgent", 1)))})
    smp = svc["dq"].engine.samples(RULES[ACCEPTED_VALUES], ST, limit=5)
    assert smp[0][0] == "values outside the accepted list" and smp[0][2] == (("high ", 2), ("Urgent", 1)) and "LIMIT 5" in conn.statements[-1]


def test_sample_limit_is_clamped(tmp_path):
    svc, conn, _ = run(tmp_path, [], {"IS NULL LIMIT": (("X",), ((1,),))})
    svc["dq"].engine.samples(RULES[NOT_NULL], ST, limit=10_000)
    assert "LIMIT 50" in conn.statements[-1]


# ------------------------------------------------------------------------ RCA from synthetic defects
def failing(rule, total=1000, failed=50, **extra):
    from copilot.services.dq_engine import DqResult
    return DqResult(rule.rule_id, rule.table.upper(), rule.column.upper(), rule.rule_type, total, failed, total - failed, round(100 * failed / total, 4), "2026-12-01T10:00:00+00:00", FAIL,
                    "qid-1", 12.0, "", extra)


def cause_titles(a):
    return [c.title for c in a.candidates]


LOAD = ("INSERT INTO ANALYTICS.FACT_CUSTOMER_ALERT (ALERT_ID, SEVERITY_RANK, REGION) SELECT a.ALERT_ID, CASE a.SEVERITY WHEN 'HIGH' THEN 3 WHEN 'LOW' THEN 1 END, c.REGION "
        "FROM RAW.CUSTOMER_ALERT a LEFT JOIN RAW.CUSTOMER c ON a.CUSTOMER_ID = c.CUSTOMER_ID")


def with_sql(sql=LOAD):
    from copilot.services.etl_lineage import analyze_script
    from copilot.services.etl_mapping import build_mapping
    sc = analyze_script(sql, ST)
    m = sc.statements[0]
    return m, build_mapping(m, ST), sc.other


def test_synthetic_null_defect_from_a_case_without_else_and_a_left_join():
    r1 = DqRule("N1", NOT_NULL, f"{DB}.ANALYTICS.FACT_CUSTOMER_ALERT", "SEVERITY_RANK")
    r2 = DqRule("N2", NOT_NULL, f"{DB}.ANALYTICS.FACT_CUSTOMER_ALERT", "REGION")
    m, mp, other = with_sql()
    a = analyze([failing(r1), failing(r2)], {"N1": r1, "N2": r2}, ST, m, mp, other)
    titles = cause_titles(a)
    assert any("CASE/conditional expression can return NULL for SEVERITY_RANK" in t for t in titles) and any("outer-join" in t for t in titles)
    case = next(c for c in a.candidates if "CASE" in c.title)
    assert ("the CASE has no ELSE branch", True) in case.checks and case.status == POTENTIAL and case.matched >= 2
    assert any("outer-joined table(s)" in t for c in a.candidates for t in c.evidence_for)


def test_nothing_is_confirmed_by_the_engine_whatever_the_evidence():
    r1 = DqRule("N1", NOT_NULL, f"{DB}.ANALYTICS.FACT_CUSTOMER_ALERT", "SEVERITY_RANK")
    m, mp, other = with_sql()
    a = analyze([failing(r1)], {"N1": r1}, ST, m, mp, other)
    assert a.candidates and all(c.status == POTENTIAL for c in a.candidates)
    run_ = type("R", (), {"run_id": "dq_x", "started_at": "t", "results": [failing(r1)]})()
    md = build_report(run_, a)
    assert "## 4. Confirmed causes" in md and "None. No cause has been confirmed. A correlation or matching pattern is not a confirmation." in md and DISCLAIMER in md


def test_a_reviewer_can_confirm_with_evidence_and_the_report_moves_it():
    r1 = DqRule("N1", NOT_NULL, f"{DB}.ANALYTICS.FACT_CUSTOMER_ALERT", "SEVERITY_RANK")
    m, mp, other = with_sql()
    a = analyze([failing(r1)], {"N1": r1}, ST, m, mp, other)
    cid = a.candidates[0].cid
    run_ = type("R", (), {"run_id": "dq_x", "started_at": "t", "results": [failing(r1)]})()
    md = build_report(run_, a, {cid: (CONFIRMED, "Verified in source: 50 rows with value URGENT")})
    sec = md.split("## 4. Confirmed causes")[1].split("## 5.")[0]
    assert cid in sec and "Verified in source" in sec and "confirmed by a reviewer" in sec


def test_duplicate_defect_points_to_join_fanout_and_non_idempotent_load():
    r = DqRule("U1", UNIQUE, f"{DB}.ANALYTICS.FACT_CUSTOMER_ALERT", "ALERT_ID")
    sql = ("INSERT INTO ANALYTICS.FACT_CUSTOMER_ALERT (ALERT_ID) SELECT a.ALERT_ID FROM RAW.CUSTOMER_ALERT a JOIN RAW.CUSTOMER c ON a.REGION_X = c.REGION")
    m, mp, other = with_sql(sql)
    a = analyze([failing(r)], {"U1": r}, ST, m, mp, other)
    fan = next(c for c in a.candidates if "fan-out" in c.title)
    idem = next(c for c in a.candidates if "idempotent" in c.title)
    assert fan.matched >= 2 and idem.matched >= 2 and fan.validation_sql and all(is_read_only(q) for q in fan.validation_sql)


def test_a_truncate_step_removes_the_idempotency_suspicion():
    r = DqRule("U1", UNIQUE, f"{DB}.ANALYTICS.FACT_CUSTOMER_ALERT", "ALERT_ID")
    m, mp, _ = with_sql("INSERT INTO ANALYTICS.FACT_CUSTOMER_ALERT (ALERT_ID) SELECT a.ALERT_ID FROM RAW.CUSTOMER_ALERT a")
    a = analyze([failing(r)], {"U1": r}, ST, m, mp, (("TRUNCATE", "TRUNCATE TABLE x"),))
    idem = next(c for c in a.candidates if "idempotent" in c.title)
    assert idem.matched == 1 and any("no TRUNCATE/DELETE" in t for t in idem.evidence_against)


def test_accepted_value_defect_detects_case_and_whitespace_variants_from_samples():
    r = RULES[ACCEPTED_VALUES]
    smp = {"R3": [("values outside the accepted list", ("SEVERITY", "N"), (("high ", 40), ("Critical", 9), ("URGENT", 1)), "")]}
    a = analyze([failing(r)], {"R3": r}, ST, samples=smp)
    c = next(c for c in a.candidates if "Case or whitespace" in c.title)
    d = next(c for c in a.candidates if "New or unexpected" in c.title)
    assert c.matched == 1 and "high " in c.evidence_for[0] and d.matched == 1 and "URGENT" in d.evidence_for[0]


def test_range_defect_detects_sentinels_and_date_defect_detects_sentinel_and_format():
    r = RULES[MIN_MAX]
    a = analyze([failing(r)], {"R5": r}, ST, samples={"R5": [("rows", ("ODOMETER_KM",), ((-1,), (-1,), (99999999,)), "")]})
    assert any("Sentinel" in c.title and c.matched for c in a.candidates)
    d = DqRule("D1", DATE_VALIDITY, T, "ALERT_TYPE", {})
    a2 = analyze([failing(d)], {"D1": d}, ST, samples={"D1": [("bad dates", ("ALERT_TYPE",), (("1900-01-01",), ("31/12/2025",)), "")]})
    assert any("Sentinel dates" in c.title and c.matched for c in a2.candidates) and any("Text dates" in c.title and c.matched for c in a2.candidates)


def test_referential_defect_detects_type_mismatch_and_key_formatting():
    child = make("RAW", "CHILD", [("K", "VARCHAR(10)", True)])
    parent = make("RAW", "PARENT", [("K", "NUMBER(10,0)", False)], pk=("K",))
    r = DqRule("F1", REF_INTEGRITY, f"{DB}.RAW.CHILD", "K", {"ref_table": f"{DB}.RAW.PARENT", "ref_column": "K"})
    a = analyze([failing(r)], {"F1": r}, [child, parent], samples={"F1": [("orphans", ("K", "N"), ((" 7", 3), ("x9", 1)), "")]})
    types = next(c for c in a.candidates if "types differ" in c.title)
    fmt = next(c for c in a.candidates if "formatting" in c.title)
    assert types.matched == 1 and "VARCHAR(10) vs NUMBER(10,0)" in types.evidence_for[0] and fmt.matched == 1


def test_reconciliation_defect_points_to_filters_and_inner_joins():
    r = RULES[ROW_COUNT]
    m, mp, other = with_sql("INSERT INTO ANALYTICS.FACT_CUSTOMER_ALERT (ALERT_ID) SELECT a.ALERT_ID FROM RAW.CUSTOMER_ALERT a JOIN RAW.CUSTOMER c ON a.CUSTOMER_ID = c.CUSTOMER_ID WHERE a.STATUS = 'OPEN'")
    a = analyze([failing(r, extra=None, source_rows=100, target_rows=60)] if False else [failing(r)], {"R7": r}, ST, m, mp, other)
    assert any("Filters" in c.title and c.matched for c in a.candidates) and any("Inner joins" in c.title and c.matched for c in a.candidates)


def test_missing_evidence_is_listed_not_hidden():
    r = RULES[NOT_NULL]
    a = analyze([failing(r)], {"R1": r}, ST)
    assert any("Transformation SQL was not supplied" in m for m in a.missing)


def test_error_results_are_observed_but_not_analysed_as_failures():
    from dataclasses import replace
    r = RULES[NOT_NULL]
    bad = replace(failing(r), status=ERROR, message="boom", total_rows=None, failed_rows=None)
    a = analyze([bad], {"R1": r}, ST)
    assert any("could not be evaluated: boom" in e.text for e in a.observed) and a.candidates == []


def test_evidence_queries_are_read_only_and_specific():
    m, mp, _ = with_sql()
    r = DqRule("N2", NOT_NULL, f"{DB}.ANALYTICS.FACT_CUSTOMER_ALERT", "REGION")
    qs = evidence_queries(r, None, ST, mp)
    assert qs and "NULLs in source column" in qs[0][0] and all(is_read_only(q) for _, q in qs)
    ref = evidence_queries(RULES[REF_INTEGRITY], None, ST)
    assert ref and "parent_rows" in ref[0][1]


def test_collect_and_analyze_through_the_service(tmp_path):
    svc, conn = make_services(tmp_path, results={
        "COUNT_IF(SEVERITY IS NOT NULL": counts(100, 3), "GROUP BY SEVERITY ORDER BY": (("SEVERITY", "N"), (("high ", 3),)),
        "MIN(SEVERITY)": (("MIN_VALUE", "MAX_VALUE", "DISTINCT_VALUES", "NULL_ROWS"), (("CRITICAL", "high ", 5, 0),))})
    rules = [RULES[ACCEPTED_VALUES]]
    run_ = svc["dq"].engine.run(rules, ST)
    samples, evidence = svc["dq"].collect(run_, rules, ST)
    a, _, _ = svc["dq"].analyze(run_, rules, ST, "", samples, evidence)
    assert samples["R3"][0][2] == (("high ", 3),) and any(e.source == "Evidence query" for e in a.observed) and a.candidates[0].status == POTENTIAL
    assert all(s.upper().startswith("SELECT") for s in conn.statements)


# --------------------------------------------------------------------------------- reports and handoff
def sample_run():
    r = DqRule("N1", NOT_NULL, f"{DB}.ANALYTICS.FACT_CUSTOMER_ALERT", "SEVERITY_RANK")
    m, mp, other = with_sql()
    ok = failing(RULES[UNIQUE], failed=0)
    ok.status, ok.failed_rows, ok.passed_rows, ok.failure_pct = PASS, 0, 1000, 0.0
    run_ = type("R", (), {"run_id": "dq_x", "started_at": "2026-12-01T10:00:00+00:00", "results": [failing(r), ok], "failed": [failing(r)]})()
    return run_, analyze(run_.results, {"N1": r, "R2": RULES[UNIQUE]}, ST, m, mp, other)


def test_report_separates_evidence_potential_confirmed_and_actions():
    run_, a = sample_run()
    md = build_report(run_, a, requirement="Alerts must have a rank")
    for h in ("## 2. Observed evidence", "## 3. Potential causes", "## 4. Confirmed causes", "## 5. Evidence still missing", "## 6. Recommended corrective actions", "## 7. Validation SQL", "## 8. Regression tests"):
        assert h in md
    assert "none has been applied" in md and "No data was or will be modified automatically" in md
    assert re.search(r"\| N1 \| .*SEVERITY_RANK \| NOT_NULL \| 1000 \| 50 \| 950 \| 5.0 \| FAIL", md)
    assert not re.search(r"(?i)\b(update|delete|drop|truncate)\s+(table|from)\b", md.split("## 6.")[1].split("## 7.")[0])


def test_report_redacts_samples_and_leaves_them_out_unless_given():
    run_, a = sample_run()
    smp = {"N1": [("rows with NULL", ("EMAIL", "N"), (("jane@example.com", 1),), "")]}
    assert "jane@example.com" not in build_report(run_, a) and "[REDACTED:email]" in build_report(run_, a, samples=smp)


def test_excel_report_has_results_evidence_and_causes():
    run_, a = sample_run()
    wb = load_workbook(io.BytesIO(build_workbook(run_, a)))
    assert wb.sheetnames == ["Results", "Observed evidence", "Potential causes", "Missing evidence"] and wb["Results"].max_row == 3
    assert wb["Potential causes"]["G2"].value == POTENTIAL


def test_prompt_inputs_contain_the_requested_parts_and_label_hypotheses():
    run_, a = sample_run()
    inp = prompt_inputs("Alerts need a rank", "RAW.CUSTOMER_ALERT", "ANALYTICS.FACT_CUSTOMER_ALERT", run_, a, LOAD, "SAMPLE", "log line")
    assert "Failed DQ rules (actual Snowflake results)" in inp["incident"] and "Transformation SQL" in inp["incident"] and "12 Regression tests" in inp["incident"]
    assert "APP-GENERATED HYPOTHESIS, not confirmed" in inp["evidence"] and "Sample records" in inp["evidence"] and "Never recommend destructive" in inp["incident"]


def test_rca_prompt_and_reply_checks_through_the_service(tmp_path):
    svc, _ = make_services(tmp_path)
    run_, a = sample_run()
    p = svc["dq"].create_prompt("Alerts need a rank", "RAW.CUSTOMER_ALERT", "ANALYTICS.FACT_CUSTOMER_ALERT", run_, a, ST, LOAD)
    assert p.workflow_key == "RCA" and "N1" in p.text and "NOT_NULL" in p.text and "Question" in p.text or "Questions to answer" in p.text
    base, warns = svc["dq"].check_reply(p, "garbage", False)
    assert base.status in ("INVALID", "VALID_WITH_WARNINGS") and isinstance(warns, list)


@pytest.mark.parametrize("text,flag", [("The root cause is confirmed: the CASE has no ELSE.", True), ("Confirmed root cause: join fan-out.", True), ("I ran the query and it returned 3 rows.", True),
                                       ("The likely cause is the CASE; this is a hypothesis to validate.", False), ("The root cause is not yet confirmed.", False)])
def test_reply_warnings(text, flag):
    assert bool(reply_warnings(text)) is flag


def test_prompt_with_credentials_in_logs_is_redacted_before_use(tmp_path):
    svc, _ = make_services(tmp_path)
    run_, a = sample_run()
    p = svc["dq"].create_prompt("req", "S", "T", run_, a, ST, "", logs="login failed password=Hunter2! token=abcdef123456")
    assert "Hunter2" not in p.text and "[REDACTED" in p.text


def test_rules_on_other_tables_do_not_get_load_process_or_join_causes_from_an_unrelated_sql():
    r = DqRule("S1", NOT_NULL, f"{DB}.RAW.CUSTOMER", "EMAIL")
    m, mp, other = with_sql()                       # the SQL loads ANALYTICS.FACT_CUSTOMER_ALERT, not RAW.CUSTOMER
    a = analyze([failing(r)], {"S1": r}, ST, m, mp, other)
    assert not any("not populated by the supplied SQL" in c.title for c in a.candidates)
    assert any("S1: no hypothesis is supported" in x for x in a.missing)


def test_case_branch_evidence_query_and_its_use():
    m, mp, other = with_sql()
    r = DqRule("N1", NOT_NULL, f"{DB}.ANALYTICS.FACT_CUSTOMER_ALERT", "SEVERITY_RANK")
    qs = evidence_queries(r, None, ST, mp)
    q = next(sql for lbl, sql in qs if lbl.startswith("Source values matching no CASE branch"))
    assert "NOT IN ('HIGH', 'LOW')" in q and is_read_only(q)
    ev = {"N1": [("Source values matching no CASE branch in SEVERITY (raw values; the CASE may normalise them first)", ("SEVERITY", "N"), (("URGENT", 7),))]}
    a = analyze([failing(r)], {"N1": r}, ST, m, mp, other, evidence=ev)
    case = next(c for c in a.candidates if "CASE" in c.title)
    assert any("URGENT" in t for t in case.evidence_for) and case.matched == 3 and case.status == POTENTIAL


def test_sample_values_are_taken_from_the_rules_own_column_when_the_sample_is_select_star():
    d = DqRule("D1", DATE_VALIDITY, T, "ALERT_TYPE", {})
    smp = {"D1": [("bad dates", ("ALERT_ID", "ALERT_TYPE"), ((1015, "1900-01-01"), (15, "31/12/2025")), "")]}      # first column is an id, not the date
    a = analyze([failing(d)], {"D1": d}, ST, samples=smp)
    sent = next(c for c in a.candidates if "Sentinel dates" in c.title)
    assert "1900-01-01" in sent.evidence_for[0] and "1015" not in " ".join(sent.evidence_for)
