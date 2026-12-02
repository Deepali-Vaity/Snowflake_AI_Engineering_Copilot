"""AST structure analysis: detection AND restraint (no false alarms on clean SQL)."""
import pytest

from copilot.services.sql_structure import (
    COMPLEXITY_WEIGHTS, PERF_DISCLAIMER, analyze_structure, format_sql, structure_text,
)

CLEAN = ("SELECT c.REGION, COUNT(*) AS n FROM RAW.CUSTOMER_ALERT a JOIN RAW.CUSTOMER c ON a.CUSTOMER_ID = c.CUSTOMER_ID "
         "WHERE a.ALERT_TS >= '2025-06-01' AND a.ALERT_TS < '2025-07-01' GROUP BY c.REGION")
SLOW = ("SELECT c.REGION, c.CUSTOMER_SEGMENT, COUNT(*) AS alerts, AVG(DATEDIFF('hour', a.ALERT_TS, a.RESOLVED_TS)) AS h "
        "FROM RAW.CUSTOMER_ALERT a, RAW.CUSTOMER c WHERE a.CUSTOMER_ID = c.CUSTOMER_ID "
        "AND TO_CHAR(a.ALERT_TS, 'YYYY-MM') = '2025-06' AND UPPER(a.SEVERITY) IN ('HIGH', 'CRITICAL') "
        "AND a.CUSTOMER_ID IN (SELECT CUSTOMER_ID FROM RAW.CUSTOMER WHERE IS_ACTIVE = TRUE) "
        "GROUP BY c.REGION, c.CUSTOMER_SEGMENT ORDER BY alerts DESC")


def checks(sql, *levels):
    r = analyze_structure(sql)
    return {f.check for f in r.findings if not levels or f.level in levels}


# ---------------------------------------------------------------------- restraint
def test_clean_query_has_no_findings_at_all():
    r = analyze_structure(CLEAN)
    assert r.parse_ok and r.findings == () and r.complexity_label == "Low"


def test_group_by_alias_ordinal_and_expression_are_accepted():
    for sql in ("SELECT c.REGION AS r, COUNT(*) FROM RAW.CUSTOMER c WHERE c.IS_ACTIVE GROUP BY r",
                "SELECT c.REGION, COUNT(*) FROM RAW.CUSTOMER c WHERE c.IS_ACTIVE GROUP BY 1",
                "SELECT UPPER(c.REGION), COUNT(*) FROM RAW.CUSTOMER c WHERE c.IS_ACTIVE GROUP BY UPPER(c.REGION)",
                "SELECT c.REGION, COUNT(*) FROM RAW.CUSTOMER c WHERE c.IS_ACTIVE GROUP BY ALL"):
        assert "invalid_grouping" not in checks(sql), sql


def test_uncorrelated_subquery_is_not_called_correlated():
    r = analyze_structure("SELECT a.ALERT_ID FROM RAW.CUSTOMER_ALERT a WHERE a.ALERT_ID > 0 AND a.CUSTOMER_ID IN "
                          "(SELECT CUSTOMER_ID FROM RAW.CUSTOMER WHERE IS_ACTIVE = TRUE)")
    assert r.metrics["subqueries"] == 1 and r.metrics["correlated_subqueries"] == 0
    assert "correlated_subquery" not in {f.check for f in r.findings}


def test_bare_column_comparison_and_function_on_the_constant_side_are_not_non_sargable():
    assert "non_sargable_predicate" not in checks(
        "SELECT 1 FROM RAW.CUSTOMER_ALERT WHERE ALERT_TS >= DATEADD(day, -7, CURRENT_TIMESTAMP()) AND SEVERITY = UPPER('high')")


def test_aggregate_in_having_is_not_non_sargable():
    assert "non_sargable_predicate" not in checks(
        "SELECT CUSTOMER_ID, COUNT(*) FROM RAW.CUSTOMER_ALERT WHERE ALERT_ID > 0 GROUP BY CUSTOMER_ID HAVING COUNT(*) > 5")


def test_deterministic_windows_and_constants_are_not_flagged():
    sql = "SELECT ALERT_ID, ROW_NUMBER() OVER (PARTITION BY CUSTOMER_ID ORDER BY ALERT_TS) AS rn FROM RAW.CUSTOMER_ALERT WHERE ALERT_ID > 0"
    assert not (checks(sql) & {"window_without_order", "window_global", "repeated_window_spec"})
    assert "repeated_expression" not in checks("SELECT CURRENT_DATE(), CURRENT_DATE() FROM RAW.PRODUCT WHERE PRODUCT_ID = 1")


# ---------------------------------------------------------------------- detection
def test_select_star_variants_are_detected_and_located():
    r = analyze_structure("SELECT * FROM RAW.PRODUCT WHERE PRODUCT_ID = 1")
    assert r.select_star == ("*",) and r.metrics["select_star"] == 1
    assert next(f for f in r.findings if f.check == "select_star").level == "warning"
    r2 = analyze_structure("SELECT p.*, c.REGION FROM RAW.PRODUCT p JOIN RAW.CUSTOMER c ON p.PRODUCT_ID = c.PRODUCT_ID WHERE p.PRODUCT_ID = 1")
    assert r2.select_star == ("P.*",)
    r3 = analyze_structure("SELECT x.A FROM (SELECT * FROM RAW.PRODUCT WHERE PRODUCT_ID = 1) x")
    assert r3.select_star == ("* (subquery)",) and next(f for f in r3.findings if f.check == "select_star").level == "info"


def test_join_count_kinds_and_conditions():
    r = analyze_structure("SELECT 1 FROM RAW.CUSTOMER_ALERT a JOIN RAW.CUSTOMER c ON a.CUSTOMER_ID = c.CUSTOMER_ID "
                          "LEFT JOIN RAW.PRODUCT p ON p.PRODUCT_ID = c.PRODUCT_ID WHERE a.ALERT_ID > 0")
    assert r.metrics["joins"] == 2 and [j.kind for j in r.joins] == ["INNER", "LEFT"]
    assert r.joins[1].table == "RAW.PRODUCT AS P" or r.joins[1].table.startswith("RAW.PRODUCT")
    assert all(j.linked and j.condition for j in r.joins) and r.metrics["cartesian_joins"] == 0


def test_cartesian_detection_comma_cross_and_constant_on():
    r = analyze_structure("SELECT 1 FROM RAW.CUSTOMER_ALERT a, RAW.CUSTOMER c")
    assert "cartesian_join" in {f.check for f in r.findings if f.level == "error"} and r.metrics["cartesian_joins"] == 1
    assert "cartesian_join" in checks("SELECT 1 FROM RAW.PRODUCT p CROSS JOIN RAW.CUSTOMER c WHERE p.PRODUCT_ID = 1", "warning")
    assert "cartesian_join" in checks("SELECT 1 FROM RAW.PRODUCT p JOIN RAW.CUSTOMER c ON 1 = 1 WHERE p.PRODUCT_ID = 1")
    linked = analyze_structure("SELECT 1 FROM RAW.CUSTOMER_ALERT a, RAW.CUSTOMER c WHERE a.CUSTOMER_ID = c.CUSTOMER_ID")
    assert "cartesian_join" not in {f.check for f in linked.findings} and linked.joins[0].kind == "COMMA" and linked.joins[0].linked


def test_nested_subqueries_kinds_depth_and_correlation():
    r = analyze_structure("SELECT a.ALERT_ID FROM RAW.CUSTOMER_ALERT a WHERE a.CUSTOMER_ID IN (SELECT c.CUSTOMER_ID FROM "
                          "RAW.CUSTOMER c WHERE EXISTS (SELECT 1 FROM RAW.PRODUCT p WHERE p.PRODUCT_ID = c.PRODUCT_ID))")
    kinds = {(s.kind, s.depth, s.correlated) for s in r.subqueries}
    assert ("IN subquery", 1, False) in kinds and ("EXISTS subquery", 2, True) in kinds
    assert r.metrics["max_subquery_depth"] == 2 and r.metrics["correlated_subqueries"] == 1


def test_ctes_derived_tables_scalar_subqueries_and_deep_nesting():
    r = analyze_structure("WITH x AS (SELECT ALERT_ID FROM RAW.CUSTOMER_ALERT WHERE ALERT_ID > 0) "
                          "SELECT (SELECT MAX(PRODUCT_ID) FROM RAW.PRODUCT WHERE PRODUCT_ID > 0) AS m, d.ALERT_ID "
                          "FROM (SELECT ALERT_ID FROM x) d WHERE d.ALERT_ID > 0")
    assert {s.kind for s in r.subqueries} == {"CTE", "scalar subquery", "derived table"} and r.metrics["ctes"] == 1
    deep = analyze_structure("SELECT 1 FROM (SELECT 1 FROM (SELECT 1 FROM (SELECT 1 AS A FROM RAW.PRODUCT WHERE PRODUCT_ID = 1) a WHERE a.A = 1) b WHERE b.A = 1) c WHERE c.A = 1")
    assert deep.metrics["max_subquery_depth"] == 3 and "deep_nesting" in {f.check for f in deep.findings}


def test_repeated_expressions_report_the_largest_and_ignore_constants():
    r = analyze_structure("SELECT UPPER(TRIM(a.SEVERITY)) AS s, COUNT(*) FROM RAW.CUSTOMER_ALERT a "
                          "WHERE UPPER(TRIM(a.SEVERITY)) <> 'LOW' GROUP BY UPPER(TRIM(a.SEVERITY))")
    assert [(x.text, x.count) for x in r.repeated] == [("UPPER(TRIM(A.SEVERITY))", 3)]       # not also TRIM(...) separately
    assert "repeated_expression" in {f.check for f in r.findings}
    r2 = analyze_structure("SELECT CASE WHEN a.SEVERITY = 'HIGH' THEN 1 ELSE 0 END AS x, SUM(CASE WHEN a.SEVERITY = 'HIGH' THEN 1 ELSE 0 END) FROM RAW.CUSTOMER_ALERT a WHERE a.ALERT_ID > 0 GROUP BY 1")
    assert any("CASE" in x.text for x in r2.repeated)


def test_missing_filter_main_query_vs_subquery_and_exemptions():
    f = next(f for f in analyze_structure("SELECT ALERT_ID FROM RAW.CUSTOMER_ALERT").findings if f.check == "missing_filter")
    assert f.level == "warning" and "reads every row" in f.message
    assert "missing_filter" not in checks("SELECT ALERT_ID FROM RAW.CUSTOMER_ALERT LIMIT 10")
    assert "missing_filter" not in checks("SELECT ALERT_ID FROM RAW.CUSTOMER_ALERT WHERE ALERT_ID > 0")
    sub = analyze_structure("SELECT x.ALERT_ID FROM (SELECT ALERT_ID FROM RAW.CUSTOMER_ALERT) x WHERE x.ALERT_ID > 0")
    assert [f.level for f in sub.findings if f.check == "missing_filter"] == ["info"]


def test_non_sargable_predicates_in_where_and_join():
    r = analyze_structure(SLOW)
    msgs = [f.message for f in r.findings if f.check == "non_sargable_predicate"]
    assert len(msgs) == 2 and any("TO_CHAR" in m for m in msgs) and any("UPPER" in m for m in msgs)
    why = next(f for f in r.findings if f.check == "non_sargable_predicate").why.lower()
    assert "can" in why and "must be measured" in why and not any(ch.isdigit() for ch in why)   # hedged; no invented numbers
    j = analyze_structure("SELECT 1 FROM RAW.CUSTOMER_ALERT a JOIN RAW.CUSTOMER c ON UPPER(a.ALERT_CODE) = UPPER(c.CUSTOMER_REF) WHERE a.ALERT_ID > 0")
    assert any("join condition" in f.message for f in j.findings if f.check == "non_sargable_predicate")
    assert "leading_wildcard_like" in checks("SELECT 1 FROM RAW.CUSTOMER WHERE EMAIL LIKE '%@example.com' AND CUSTOMER_ID > 0")
    assert "leading_wildcard_like" not in checks("SELECT 1 FROM RAW.CUSTOMER WHERE EMAIL LIKE 'a%' AND CUSTOMER_ID > 0")


def test_aggregation_inspection():
    r = analyze_structure("SELECT REGION, COUNT(*) AS n, COUNT(DISTINCT CUSTOMER_ID) AS d, AVG(IS_ACTIVE::INT) FROM RAW.CUSTOMER "
                          "WHERE CUSTOMER_ID > 0 GROUP BY REGION HAVING COUNT(*) > 1")
    assert [(a.function, a.distinct) for a in r.aggregates] == [("COUNT", False), ("COUNT", True), ("AVG", False)]
    assert r.group_by == ("REGION",) and r.having and "count_distinct" in {f.check for f in r.findings}


def test_invalid_grouping_is_an_error():
    r = analyze_structure("SELECT c.REGION, c.CUSTOMER_SEGMENT, COUNT(*) FROM RAW.CUSTOMER c WHERE c.IS_ACTIVE GROUP BY c.REGION")
    f = next(f for f in r.findings if f.check == "invalid_grouping")
    assert f.level == "error" and "CUSTOMER_SEGMENT" in f.message
    assert "invalid_grouping" in checks("SELECT REGION, COUNT(*) FROM RAW.CUSTOMER WHERE IS_ACTIVE")      # mixed agg and column, no GROUP BY


def test_window_function_inspection():
    r = analyze_structure("SELECT ALERT_ID, ROW_NUMBER() OVER (PARTITION BY CUSTOMER_ID) AS rn, RANK() OVER (ORDER BY ALERT_TS) AS rk, "
                          "SUM(ODOMETER_KM) OVER (PARTITION BY CUSTOMER_ID ORDER BY ALERT_TS) AS run FROM RAW.CUSTOMER_ALERT WHERE ALERT_ID > 0")
    assert [w.function for w in r.windows] == ["ROW_NUMBER", "RANK", "SUM"] and r.metrics["window_functions"] == 3
    assert r.windows[0].order_by == () and r.windows[0].text == "ROW_NUMBER() OVER (PARTITION BY CUSTOMER_ID)"   # no injected ORDER BY
    assert r.windows[2].partition_by == ("CUSTOMER_ID",) and r.windows[2].order_by == ("ALERT_TS",)
    assert {"window_without_order", "window_global"} <= {f.check for f in r.findings}


def test_repeated_window_specification():
    sql = ("SELECT SUM(A) OVER (PARTITION BY G ORDER BY T) AS s, AVG(A) OVER (PARTITION BY G ORDER BY T) AS a FROM RAW.PRODUCT WHERE A > 0")
    assert "repeated_window_spec" in checks(sql)


def test_union_distinct_order_by_and_distinct_with_join():
    c = checks("SELECT DISTINCT a.CUSTOMER_ID FROM RAW.CUSTOMER_ALERT a JOIN RAW.CUSTOMER c ON a.CUSTOMER_ID = c.CUSTOMER_ID WHERE a.ALERT_ID > 0 "
               "UNION SELECT CUSTOMER_ID FROM RAW.CUSTOMER WHERE IS_ACTIVE ORDER BY 1")
    assert {"union_distinct", "order_by_without_limit", "distinct_with_join"} <= c
    assert "union_distinct" not in checks("SELECT 1 FROM RAW.PRODUCT WHERE PRODUCT_ID = 1 UNION ALL SELECT 2 FROM RAW.PRODUCT WHERE PRODUCT_ID = 1")
    assert "order_by_in_subquery" in checks("SELECT x.A FROM (SELECT ALERT_ID AS A FROM RAW.CUSTOMER_ALERT WHERE ALERT_ID > 0 ORDER BY ALERT_ID) x WHERE x.A > 0")


# ------------------------------------------------------------------ complexity index
def test_complexity_index_is_a_transparent_weighted_sum():
    r = analyze_structure(SLOW)
    expected = round(sum(COMPLEXITY_WEIGHTS[k] * r.metrics[k] for k in COMPLEXITY_WEIGHTS), 1)
    assert r.complexity_score == expected and r.complexity_label in ("Low", "Medium", "High")
    assert analyze_structure(SLOW).complexity_score > analyze_structure(CLEAN).complexity_score


def test_bands_low_medium_high():
    assert analyze_structure("SELECT 1 FROM RAW.PRODUCT WHERE PRODUCT_ID = 1").complexity_label == "Low"
    heavy = ("SELECT " + ", ".join(f"ROW_NUMBER() OVER (PARTITION BY A{i} ORDER BY B{i}) AS r{i}" for i in range(8))
             + " FROM T1 a, T2 b, T3 c, T4 d WHERE x IN (SELECT y FROM T5 WHERE z IN (SELECT w FROM T6))")
    assert analyze_structure(heavy).complexity_label == "High"


# ----------------------------------------------------------------------- robustness
@pytest.mark.parametrize("sql", ["", "   ", None, "SELEC FROM", "SELECT 1; SELECT 2", "-- only a comment", "SELEC",
                                 "DROP TABLE RAW.PRODUCT", "SHOW TABLES"])
def test_bad_input_is_reported_not_raised(sql):
    r = analyze_structure(sql)
    assert r.parse_ok is False and r.error and r.findings == ()


def test_trailing_comment_after_semicolon_does_not_make_two_statements():
    assert analyze_structure("SELECT 1 FROM RAW.PRODUCT WHERE PRODUCT_ID = 1; -- note").parse_ok


def test_dml_and_ddl_are_analysed_without_error():
    assert analyze_structure("INSERT INTO ANALYTICS.F (A) SELECT ALERT_ID FROM RAW.CUSTOMER_ALERT WHERE ALERT_ID > 0").kind == "INSERT"
    assert analyze_structure("CREATE TABLE ANALYTICS.T AS SELECT ALERT_ID FROM RAW.CUSTOMER_ALERT WHERE ALERT_ID > 0").kind == "CREATE"


# ---------------------------------------------------------------- text and formatting
def test_structure_text_is_labelled_as_derived_not_measured():
    t = structure_text(analyze_structure(SLOW))
    assert "computed by this application from the SQL text; nothing here was measured" in t
    assert "not a runtime prediction" in t and "RAW.CUSTOMER_ALERT" in t and "non_sargable_predicate" in t
    assert structure_text(analyze_structure("SELEC")).startswith("Structure not available")


def test_the_performance_disclaimer_is_exactly_the_required_wording():
    assert PERF_DISCLAIMER == ("A structurally simpler query is not necessarily faster. Performance must be measured "
                               "using actual Snowflake execution evidence.")
    assert analyze_structure(SLOW).disclaimer == PERF_DISCLAIMER


def test_formatting_is_verified_and_keeps_comments():
    f = format_sql("-- note\nselect a.alert_id,count(*) n from raw.customer_alert a where a.alert_id>0 group by a.alert_id")
    assert f.ok and f.verified is True and "SELECT" in f.text and "\n" in f.text and "note" in f.text
    assert f.text.rstrip().endswith(";") and "regenerates" in f.note


def test_formatting_handles_multi_statement_bad_and_dml_input():
    m = format_sql("select 1; select 2")
    assert m.ok and m.text.count(";") == 2 and m.verified is None
    assert format_sql("SELEC FROM").ok is False and "Cannot format" in format_sql("SELEC FROM").note
    assert format_sql("").ok is False
    assert format_sql("insert into t select 1").ok is True
