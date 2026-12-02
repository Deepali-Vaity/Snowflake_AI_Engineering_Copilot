"""SQL analysis against real-shaped metadata. Findings must be accurate AND must not cry wolf."""
import pytest

from copilot.services.sql_analysis import DISCLAIMER, ERROR, INFO, WARNING, SqlAnalyzer
from tests.structures import all_structures, make

A = SqlAnalyzer(all_structures())


def run(sql, analyzer=A):
    return analyzer.analyze(sql)


def checks(report, level=None):
    return {f.check for f in report.findings if level is None or f.level == level}


def msgs(report, check):
    return [f.message for f in report.findings if f.check == check]


# ------------------------------------------------------------------ happy path
GOOD = ("SELECT c.REGION, COUNT(*) AS n FROM RAW.CUSTOMER_ALERT a JOIN RAW.CUSTOMER c "
        "ON a.CUSTOMER_ID = c.CUSTOMER_ID WHERE a.SEVERITY = 'HIGH' GROUP BY c.REGION ORDER BY n DESC")


def test_good_query_has_no_errors_or_warnings():
    r = run(GOOD)
    assert r.syntax_valid and r.errors == [] and r.warnings == []
    assert r.statements[0].kind == "SELECT" and r.statements[0].executable
    assert r.disclaimer == DISCLAIMER and "cannot prove" in DISCLAIMER


def test_alias_in_order_by_group_by_and_where_is_not_a_missing_column():
    r = run("SELECT SEVERITY AS sev, COUNT(*) AS n FROM RAW.CUSTOMER_ALERT WHERE ALERT_TS > '2025-01-01' "
            "GROUP BY sev ORDER BY n")
    assert r.errors == []


def test_correlated_subquery_and_cte_are_resolved_without_false_positives():
    assert run("SELECT a.ALERT_ID FROM RAW.CUSTOMER_ALERT a WHERE EXISTS "
               "(SELECT 1 FROM RAW.CUSTOMER c WHERE c.CUSTOMER_ID = a.CUSTOMER_ID)").errors == []
    assert run("WITH r AS (SELECT CUSTOMER_ID AS CID FROM RAW.CUSTOMER_ALERT WHERE SEVERITY = 'HIGH') "
               "SELECT c.REGION FROM r JOIN RAW.CUSTOMER c ON r.CID = c.CUSTOMER_ID").errors == []


def test_sequence_pseudo_columns_are_not_flagged():
    assert run("SELECT MYSEQ.NEXTVAL FROM RAW.PRODUCT WHERE PRODUCT_ID = 1").errors == []


# ------------------------------------------------------------ columns and names
def test_missing_columns_are_found_with_suggestions():
    r = run("SELECT a.ALERT_ID, a.SEVRITY, c.EMAILL FROM RAW.CUSTOMER_ALERT a JOIN RAW.CUSTOMER c "
            "ON a.CUSTOMER_ID = c.CUSTOMER_ID")
    m = msgs(r, "missing_column")
    assert len(m) == 2 and any("SEVRITY" in x and "SEVERITY" in x for x in m)
    assert any("EMAILL" in x and "EMAIL" in x for x in m) and all(f.level == ERROR for f in r.findings if f.check == "missing_column")


def test_ambiguous_unqualified_column_is_an_error_naming_both_tables():
    r = run("SELECT CUSTOMER_ID FROM RAW.CUSTOMER_ALERT a JOIN RAW.CUSTOMER c ON a.CUSTOMER_ID = c.CUSTOMER_ID")
    m = msgs(r, "ambiguous_column")
    assert len(m) == 1 and "CUSTOMER_ALERT" in m[0] and "CUSTOMER " in m[0] + " "


def test_unqualified_column_unique_to_one_table_is_fine():
    assert run("SELECT REGION FROM RAW.CUSTOMER_ALERT a JOIN RAW.CUSTOMER c ON a.CUSTOMER_ID = c.CUSTOMER_ID "
               "WHERE a.SEVERITY = 'HIGH'").errors == []


def test_unknown_alias_is_reported():
    r = run("SELECT zz.ALERT_ID FROM RAW.CUSTOMER_ALERT a WHERE a.SEVERITY = 'HIGH'")
    assert any("'zz' is not a table or alias" in m for m in msgs(r, "missing_column"))


def test_cte_column_checked_against_cte_output():
    r = run("WITH r AS (SELECT CUSTOMER_ID AS CID FROM RAW.CUSTOMER_ALERT) SELECT r.NOPE FROM r")
    assert msgs(r, "missing_column") and not run("WITH r AS (SELECT CUSTOMER_ID AS CID FROM RAW.CUSTOMER_ALERT) "
                                                   "SELECT r.CID FROM r").errors


def test_unknown_table_warns_with_suggestion_and_skips_column_errors():
    r = run("SELECT x.A FROM RAW.CUSTOMR x WHERE x.A = 1")
    assert checks(r, WARNING) == {"table_unknown"} and "CUSTOMER" in msgs(r, "table_unknown")[0]
    assert r.errors == []                                   # cannot judge columns of an unknown table


def test_without_any_metadata_no_name_based_findings_are_made():
    r = SqlAnalyzer().analyze("SELECT x.A, y.B FROM S.T1 x JOIN S.T2 y ON x.ID = y.ID WHERE x.A = 1")
    assert r.errors == [] and not (checks(r) & {"table_unknown", "missing_column", "ambiguous_column"})


def test_quoted_lower_case_identifiers_are_warned_about():
    r = run('SELECT "alert_id" FROM RAW."customer_alert"')
    m = msgs(r, "identifier")
    assert len(m) == 2 and all("case-sensitive" in x for x in m) and "NOT match" in m[0]


def test_quoted_upper_case_identifiers_are_fine():
    assert "identifier" not in checks(run('SELECT "ALERT_ID" FROM RAW."CUSTOMER_ALERT" WHERE "ALERT_ID" = 1'))


# ---------------------------------------------------------------------- joins
def test_comma_join_without_condition_is_a_cartesian_product_error():
    r = run("SELECT a.ALERT_ID FROM RAW.CUSTOMER_ALERT a, RAW.CUSTOMER c")
    assert any("cartesian product" in m for m in msgs(r, "join_condition")) and r.errors


def test_comma_join_with_where_condition_is_only_informational():
    r = run("SELECT a.ALERT_ID FROM RAW.CUSTOMER_ALERT a, RAW.CUSTOMER c WHERE a.CUSTOMER_ID = c.CUSTOMER_ID")
    assert r.errors == [] and checks(r, INFO) >= {"join_condition"} and "Prefer explicit JOIN" in msgs(r, "join_condition")[0]


def test_cross_join_and_constant_on_condition_are_warned():
    assert run("SELECT 1 FROM RAW.PRODUCT p CROSS JOIN RAW.CUSTOMER c WHERE p.PRODUCT_ID = 1").warnings
    r = run("SELECT 1 FROM RAW.PRODUCT p JOIN RAW.CUSTOMER c ON 1 = 1 WHERE p.PRODUCT_ID = 1")
    assert any("does not compare two columns" in m for m in msgs(r, "join_condition"))


def test_join_on_mismatched_types_is_flagged():
    r = run("SELECT 1 FROM RAW.CUSTOMER_ALERT a JOIN RAW.CUSTOMER c ON a.ALERT_CODE = c.CUSTOMER_ID WHERE a.SEVERITY = 'X'")
    assert any("different types" in m and "VARCHAR(12)" in m and "NUMBER(10,0)" in m for m in msgs(r, "type_compat"))


def test_join_on_nullable_key_is_noted():
    r = run("SELECT 1 FROM RAW.CUSTOMER_ALERT a JOIN RAW.CUSTOMER c ON a.CUSTOMER_ID = c.CUSTOMER_ID WHERE a.SEVERITY = 'X'")
    assert any("nullable" in m for m in msgs(r, "null_handling"))


def test_left_join_filtered_on_right_table_behaves_like_inner_join():
    r = run("SELECT a.ALERT_ID FROM RAW.CUSTOMER_ALERT a LEFT JOIN RAW.CUSTOMER c ON a.CUSTOMER_ID = c.CUSTOMER_ID "
            "WHERE c.REGION = 'EMEA'")
    assert any("behaves like an INNER JOIN" in m for m in msgs(r, "null_handling"))
    ok = run("SELECT a.ALERT_ID FROM RAW.CUSTOMER_ALERT a LEFT JOIN RAW.CUSTOMER c ON a.CUSTOMER_ID = c.CUSTOMER_ID "
             "AND c.REGION = 'EMEA' WHERE c.CUSTOMER_ID IS NULL")
    assert not any("INNER JOIN" in m for m in msgs(ok, "null_handling"))


# -------------------------------------------------------------- duplicate joins
def test_join_to_declared_primary_key_is_info_with_probe_candidate():
    r = run(GOOD)
    cand = r.candidates
    assert len(cand) == 1 and cand[0].table.endswith("RAW.CUSTOMER") and cand[0].columns == ("CUSTOMER_ID",)
    assert cand[0].declared_pk is True
    assert "does not enforce keys" in msgs(r, "duplicate_join")[0]
    assert all(f.level == INFO for f in r.findings if f.check == "duplicate_join")


def test_join_to_non_key_columns_warns_about_row_multiplication():
    r = run("SELECT c.CUSTOMER_ID FROM RAW.CUSTOMER c JOIN RAW.CUSTOMER_ALERT a ON c.CUSTOMER_ID = a.CUSTOMER_ID "
            "WHERE c.IS_ACTIVE = TRUE")
    w = [f for f in r.findings if f.check == "duplicate_join" and f.level == WARNING]
    assert len(w) == 1 and "multiply rows" in w[0].message and "CUSTOMER_ALERT(CUSTOMER_ID)" in w[0].message
    assert r.candidates[0].declared_pk is False


def test_only_the_joined_table_is_checked_for_fan_out():
    r = run(GOOD)   # joined table is the dimension; the many-side alert table must not be accused
    assert not any("CUSTOMER_ALERT(" in m for m in msgs(r, "duplicate_join"))


# ------------------------------------------------------------------ NULL handling
def test_equals_null_is_an_error_but_is_null_is_fine():
    assert any("never true" in m for m in msgs(run("SELECT 1 FROM RAW.CUSTOMER_ALERT WHERE RESOLVED_TS = NULL"), "null_handling"))
    assert any("never true" in m for m in msgs(run("SELECT 1 FROM RAW.CUSTOMER_ALERT WHERE RESOLVED_TS <> NULL"), "null_handling"))
    assert not run("SELECT 1 FROM RAW.CUSTOMER_ALERT WHERE RESOLVED_TS IS NULL AND ALERT_ID > 5").errors


def test_update_set_null_is_not_mistaken_for_a_comparison():
    r = run("UPDATE RAW.CUSTOMER SET EMAIL = NULL WHERE CUSTOMER_ID = 5")
    assert r.errors == []


def test_not_in_subquery_null_trap():
    r = run("SELECT ALERT_ID FROM RAW.CUSTOMER_ALERT WHERE CUSTOMER_ID NOT IN (SELECT CUSTOMER_ID FROM RAW.CUSTOMER)")
    assert any("NOT IN (subquery)" in m for m in msgs(r, "null_handling"))
    assert not any("NOT IN" in m for m in msgs(run("SELECT ALERT_ID FROM RAW.CUSTOMER_ALERT WHERE CUSTOMER_ID IN "
                                                    "(SELECT CUSTOMER_ID FROM RAW.CUSTOMER)"), "null_handling"))


def test_concatenating_nullable_columns_is_noted():
    r = run("SELECT c.FULL_NAME || ' ' || c.EMAIL FROM RAW.CUSTOMER c WHERE c.CUSTOMER_ID = 1")
    assert any("COALESCE" in m for m in msgs(r, "null_handling"))


# ------------------------------------------------------------------- types, filters
def test_literal_type_mismatches():
    r = run("SELECT ALERT_ID FROM RAW.CUSTOMER_ALERT WHERE ODOMETER_KM = '100' AND ALERT_CODE = 5")
    m = msgs(r, "type_compat")
    assert any("compared with the string '100'" in x for x in m) and any("compared with the number 5" in x for x in m)
    assert not msgs(run("SELECT 1 FROM RAW.CUSTOMER_ALERT WHERE ODOMETER_KM = 100 AND SEVERITY = 'HIGH'"), "type_compat")


def test_missing_filter_on_large_table_and_none_on_small_or_filtered():
    assert any("15,000 rows" in m for m in msgs(run("SELECT ALERT_ID FROM RAW.CUSTOMER_ALERT"), "missing_filter"))
    assert not msgs(run("SELECT PRODUCT_ID FROM RAW.PRODUCT"), "missing_filter")                 # 24 rows
    assert not msgs(run("SELECT ALERT_ID FROM RAW.CUSTOMER_ALERT WHERE ALERT_ID > 1"), "missing_filter")
    assert not msgs(run("SELECT ALERT_ID FROM RAW.CUSTOMER_ALERT LIMIT 10"), "missing_filter")


def test_huge_table_is_a_warning_not_just_info():
    big = make("RAW", "BIG", [("ID", "NUMBER(10,0)", False)], rows=5_000_000)
    r = SqlAnalyzer([big]).analyze("SELECT ID FROM RAW.BIG")
    assert [f.level for f in r.findings if f.check == "missing_filter"] == [WARNING]


def test_select_star_is_flagged_as_info():
    assert "select_star" in checks(run("SELECT * FROM RAW.PRODUCT"), INFO)


# ------------------------------------------------------------- DML / DDL / counts
def test_classification_and_execution_eligibility():
    cases = {"SELECT 1": ("SELECT", "SELECT", True), "DELETE FROM RAW.CUSTOMER WHERE CUSTOMER_ID = 1": ("DELETE", "DML", False),
             "UPDATE RAW.CUSTOMER SET EMAIL = 'x' WHERE CUSTOMER_ID = 1": ("UPDATE", "DML", False),
             "CREATE TABLE ANALYTICS.T1 (A NUMBER)": ("CREATE", "DDL", False), "DROP TABLE RAW.PRODUCT": ("DROP", "DDL", False),
             "TRUNCATE TABLE RAW.PRODUCT": ("TRUNCATE", "DDL", False)}
    for sql, (kind, cat, ex) in cases.items():
        s = run(sql).statements[0]
        assert (s.kind, s.category, s.executable) == (kind, cat, ex), sql


def test_dml_and_ddl_are_explicitly_marked_not_executable_by_the_app():
    for sql in ("INSERT INTO ANALYTICS.FACT_CUSTOMER_ALERT (ALERT_ID) SELECT ALERT_ID FROM RAW.CUSTOMER_ALERT WHERE ALERT_ID > 1",
                "DROP TABLE RAW.PRODUCT"):
        text = " ".join(msgs(run(sql), "classification"))
        assert "will NOT be executed by this application" in text and "manually in Snowflake" in text


def test_delete_or_update_without_where_is_an_error():
    assert any("every row" in m for m in msgs(run("DELETE FROM RAW.CUSTOMER_ALERT"), "missing_filter"))
    assert any("every row" in m for m in msgs(run("UPDATE RAW.CUSTOMER SET EMAIL = 'x'"), "missing_filter"))


def test_create_table_does_not_flag_its_own_new_name_as_unknown():
    assert "table_unknown" not in checks(run("CREATE TABLE ANALYTICS.NEW_ONE (A NUMBER)"))


def test_multiple_statements_reported_once_and_each_classified():
    r = run("SELECT 1; DROP TABLE RAW.PRODUCT")
    assert r.statement_count == 2 and [s.kind for s in r.statements] == ["SELECT", "DROP"]
    assert len(msgs(r, "statement_count")) == 1
    assert [s.executable for s in r.statements] == [True, False]


@pytest.mark.parametrize("sql", ["", "   ", None, "-- only a comment", "SELEC FROM", "SELECT * FROM", "((("])
def test_bad_input_never_raises_and_is_reported(sql):
    r = run(sql)
    assert r.errors and not r.syntax_valid and not r.statements[0].executable


def test_syntax_error_message_is_clear():
    r = run("SELEC * FROM RAW.PRODUCT")
    assert msgs(r, "syntax")[0].startswith("Syntax error:")


# ------------------------------------------------------------------ INSERT mapping
INSERT_OK = ("INSERT INTO ANALYTICS.FACT_CUSTOMER_ALERT (ALERT_ID, CUSTOMER_ID, SEVERITY) "
             "SELECT a.ALERT_ID, a.CUSTOMER_ID, a.SEVERITY FROM RAW.CUSTOMER_ALERT a WHERE a.ALERT_TS > '2025-01-01'")


def test_valid_insert_select_has_no_errors():
    r = run(INSERT_OK)
    assert r.errors == [] and r.statements[0].kind == "INSERT" and r.statements[0].category == "DML"


def test_insert_with_wrong_target_column_and_count_mismatch():
    r = run("INSERT INTO ANALYTICS.FACT_CUSTOMER_ALERT (ALERT_ID, CUSTOMER_IDD, SEVERITY) "
            "SELECT a.ALERT_ID, a.ALERT_TS FROM RAW.CUSTOMER_ALERT a WHERE a.ALERT_ID > 1")
    assert any("CUSTOMER_IDD" in m and "CUSTOMER_ID" in m for m in msgs(r, "missing_column"))
    assert any("returns 2 column(s) but 3" in m for m in msgs(r, "insert_mapping"))


def test_insert_type_and_nullability_issues():
    r = run("INSERT INTO ANALYTICS.FACT_CUSTOMER_ALERT (ALERT_ID, SEVERITY_RANK) "
            "SELECT a.ALERT_ID, a.SEVERITY FROM RAW.CUSTOMER_ALERT a WHERE a.ALERT_ID > 1")
    assert any("SEVERITY (VARCHAR(10)) -> SEVERITY_RANK (NUMBER(1,0))" in m and "TRY_CAST" in m for m in msgs(r, "type_compat"))
    target = make("ANALYTICS", "STRICT", [("ID", "NUMBER(12,0)", False), ("NOTE", "VARCHAR(5)", False)])
    r2 = SqlAnalyzer(all_structures() + [target]).analyze(
        "INSERT INTO ANALYTICS.STRICT (ID) SELECT a.ALERT_ID FROM RAW.CUSTOMER_ALERT a WHERE a.ALERT_ID > 1")
    assert any("NOTE is NOT NULL without a default" in m for m in msgs(r2, "insert_mapping"))
    r3 = SqlAnalyzer(all_structures() + [target]).analyze(
        "INSERT INTO ANALYTICS.STRICT (ID, NOTE) SELECT a.ALERT_ID, a.STATUS FROM RAW.CUSTOMER_ALERT a WHERE a.ALERT_ID > 1")
    assert any("nullable but target NOTE is NOT NULL" in m for m in msgs(r3, "null_handling"))
    assert any("STATUS (VARCHAR(15)) -> NOTE (VARCHAR(5))" in m and "shorter than source length 15" in m
               for m in msgs(r3, "type_compat"))


def test_insert_without_column_list_and_with_star_are_warned():
    r = run("INSERT INTO ANALYTICS.FACT_CUSTOMER_ALERT SELECT * FROM RAW.CUSTOMER_ALERT WHERE ALERT_ID > 1")
    assert any("by position" in m for m in msgs(r, "insert_mapping"))
    r2 = run("INSERT INTO ANALYTICS.FACT_CUSTOMER_ALERT (ALERT_ID) SELECT a.ALERT_ID FROM RAW.CUSTOMER_ALERT a WHERE a.ALERT_ID > 1")
    assert not any("by position" in m for m in msgs(r2, "insert_mapping"))


# -------------------------------------------------------------------- robustness
def test_analysis_continues_when_one_check_fails(monkeypatch):
    an = SqlAnalyzer(all_structures())
    monkeypatch.setattr(an, "_check_identifiers", lambda ctx: (_ for _ in ()).throw(RuntimeError("boom")))
    r = an.analyze(GOOD)
    assert any(f.check == "analysis_skipped" for f in r.findings) and r.syntax_valid and r.statements[0].executable


def test_findings_are_sorted_errors_first():
    r = run("SELECT a.NOPE FROM RAW.CUSTOMER_ALERT a, RAW.CUSTOMER c")
    levels = [f.level for f in r.statements[0].findings]
    assert levels == sorted(levels, key={ERROR: 0, WARNING: 1, INFO: 2}.get)
