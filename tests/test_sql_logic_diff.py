"""Structural logic comparison: what must be detected, and what must NOT be flagged."""
import pytest

from copilot.services.sql_logic_diff import compare_logic

BASE = """SELECT c.REGION, COUNT(*) AS n, AVG(a.ODOMETER_KM) AS avg_km
FROM RAW.CUSTOMER_ALERT a, RAW.CUSTOMER c
WHERE a.CUSTOMER_ID = c.CUSTOMER_ID AND UPPER(a.SEVERITY) = 'HIGH' AND a.RESOLVED_TS = NULL
GROUP BY c.REGION ORDER BY n DESC"""


def areas(d, affecting=True):
    return {(c.area, c.kind) for c in d.changes if c.affects_results == affecting}


# ----------------------------------------------------------- must NOT be flagged
def test_case_and_whitespace_only_is_identical():
    lowered = BASE.lower().replace("'high'", "'HIGH'").replace("\n", "   ")      # string literals keep their case
    d = compare_logic(BASE, lowered)
    assert d.comparable and d.identical_text and d.changes == ()


def test_changing_the_case_of_a_string_literal_IS_a_change():
    d = compare_logic(BASE, BASE.replace("'HIGH'", "'high'"))      # 'high' <> 'HIGH' in Snowflake
    assert d.result_affecting and not d.identical_text


def test_comma_join_rewritten_as_explicit_join_is_not_a_logic_change():
    new = BASE.replace("FROM RAW.CUSTOMER_ALERT a, RAW.CUSTOMER c\nWHERE a.CUSTOMER_ID = c.CUSTOMER_ID AND",
                       "FROM RAW.CUSTOMER_ALERT a JOIN RAW.CUSTOMER c ON a.CUSTOMER_ID = c.CUSTOMER_ID\nWHERE")
    d = compare_logic(BASE, new)
    assert d.changes == () and not d.identical_text and "No logic differences detected" in d.summary


def test_alias_renames_and_predicate_reordering_are_not_changes():
    new = ("SELECT x.REGION, COUNT(*) AS n, AVG(y.ODOMETER_KM) AS avg_km FROM RAW.CUSTOMER_ALERT y, RAW.CUSTOMER x "
           "WHERE x.CUSTOMER_ID = y.CUSTOMER_ID AND y.RESOLVED_TS = NULL AND UPPER(y.SEVERITY) = 'HIGH' "
           "GROUP BY x.REGION ORDER BY n DESC")
    assert compare_logic(BASE, new).changes == ()


def test_equality_operand_order_is_irrelevant():
    assert compare_logic("SELECT 1 FROM A a JOIN B b ON a.ID = b.ID", "SELECT 1 FROM A a JOIN B b ON b.ID = a.ID").changes == ()


# ----------------------------------------------------------------- must be detected
@pytest.mark.parametrize("name,new,expected", [
    ("= NULL to IS NULL", BASE.replace("a.RESOLVED_TS = NULL", "a.RESOLVED_TS IS NULL"),
     {("filter", "removed"), ("filter", "added")}),
    ("filter value", BASE.replace("'HIGH'", "'CRITICAL'"), {("filter", "removed"), ("filter", "added")}),
    ("filter dropped", BASE.replace(" AND UPPER(a.SEVERITY) = 'HIGH'", ""), {("filter", "removed")}),
    ("filter added", BASE + "\n".replace("ORDER", "ORDER"), set()),   # placeholder replaced below
    ("aggregate", BASE.replace("AVG(a.ODOMETER_KM)", "SUM(a.ODOMETER_KM)"),
     {("aggregation", "removed"), ("aggregation", "added"), ("projection", "removed"), ("projection", "added")}),
    ("column removed", BASE.replace(", AVG(a.ODOMETER_KM) AS avg_km", ""),
     {("aggregation", "removed"), ("projection", "removed")}),
    ("group by", BASE.replace("GROUP BY c.REGION", "GROUP BY c.REGION, c.CUSTOMER_SEGMENT").replace("SELECT c.REGION", "SELECT c.REGION"),
     {("grouping", "added")}),
    ("table swapped", BASE.replace("RAW.CUSTOMER c", "RAW.CUSTOMER_ARCHIVE c"), {("tables", "removed"), ("tables", "added")}),
    ("distinct", BASE.replace("SELECT c.REGION", "SELECT DISTINCT c.REGION"), {("distinct", "changed")}),
    ("limit", BASE + " LIMIT 10", {("limit", "changed")}),
])
def test_result_affecting_changes_are_detected(name, new, expected):
    if name == "filter added":
        new = BASE.replace("AND a.RESOLVED_TS = NULL", "AND a.RESOLVED_TS = NULL AND a.ODOMETER_KM > 0")
        expected = {("filter", "added")}
    d = compare_logic(BASE, new)
    assert d.comparable and expected <= areas(d), (name, [c.text for c in d.changes])
    assert d.result_affecting and "can alter results" in d.summary


def test_inner_to_left_join_reports_join_kind_and_the_moved_condition():
    new = BASE.replace("FROM RAW.CUSTOMER_ALERT a, RAW.CUSTOMER c\nWHERE a.CUSTOMER_ID = c.CUSTOMER_ID AND",
                       "FROM RAW.CUSTOMER_ALERT a LEFT JOIN RAW.CUSTOMER c ON a.CUSTOMER_ID = c.CUSTOMER_ID\nWHERE")
    d = compare_logic(BASE, new)
    assert ("join kind", "changed") in areas(d) and ("join condition", "moved") in areas(d)
    kind = next(c for c in d.changes if c.area == "join kind")
    assert kind.before == "INNER" and kind.after == "LEFT"


def test_outer_join_condition_change_is_detected():
    a = "SELECT 1 FROM A a LEFT JOIN B b ON a.ID = b.ID AND b.ACTIVE = TRUE"
    b = "SELECT 1 FROM A a LEFT JOIN B b ON a.ID = b.ID"
    assert ("join condition", "removed") in areas(compare_logic(a, b))


def test_window_having_and_set_operation_changes():
    w1 = "SELECT ID, ROW_NUMBER() OVER (PARTITION BY G ORDER BY T) AS rn FROM X"
    w2 = "SELECT ID, ROW_NUMBER() OVER (PARTITION BY G ORDER BY T DESC) AS rn FROM X"
    assert ("window", "added") in areas(compare_logic(w1, w2))
    h1 = "SELECT G, COUNT(*) FROM X GROUP BY G HAVING COUNT(*) > 1"
    h2 = "SELECT G, COUNT(*) FROM X GROUP BY G HAVING COUNT(*) > 5"
    assert ("having", "added") in areas(compare_logic(h1, h2))
    assert ("set operation", "changed") in areas(compare_logic("SELECT 1 UNION SELECT 2", "SELECT 1 UNION ALL SELECT 2"))


def test_ordering_only_change_is_presentation_not_result_affecting():
    d = compare_logic(BASE, BASE.replace("ORDER BY n DESC", "ORDER BY n ASC"))
    assert d.result_affecting == [] and areas(d, affecting=False) == {("ordering", "changed")}
    assert "presentation-only" in d.summary


def test_projection_reordering_is_reported_as_a_column_order_change():
    d = compare_logic("SELECT A, B FROM T WHERE A > 0", "SELECT B, A FROM T WHERE A > 0")
    assert [(c.area, c.before) for c in d.changes] == [("projection", "column order")]


# ----------------------------------------------------------------------- robustness
@pytest.mark.parametrize("a,b", [(BASE, "SELEC FROM"), ("", BASE), (BASE, "SELECT 1; SELECT 2"), ("SELEC", "SELEC"),
                                  (BASE, "DELETE FROM RAW.CUSTOMER WHERE ID = 1"), ("INSERT INTO T SELECT 1", "INSERT INTO T SELECT 1")])
def test_unparsable_or_multi_statement_input_is_reported_not_raised(a, b):
    d = compare_logic(a, b)
    assert d.comparable is False and d.error and "Cannot compare" in d.summary


def test_every_result_affecting_change_is_readable_text():
    d = compare_logic(BASE, BASE.replace("'HIGH'", "'CRITICAL'"))
    assert [c.text for c in d.changes] == [
        "filter: removed `UPPER(CUSTOMER_ALERT.SEVERITY) = 'HIGH'`", "filter: added `UPPER(CUSTOMER_ALERT.SEVERITY) = 'CRITICAL'`"]


def test_the_limits_of_the_comparison_are_stated():
    assert "not proof of equivalence" in compare_logic(BASE, BASE).note


# ---- comments are not logic (found by round-tripping the sample file, which starts with comments)
COMMENTED = "-- header comment\nSELECT c.REGION, COUNT(*) AS n /* count */\nFROM RAW.CUSTOMER_ALERT a, RAW.CUSTOMER c -- join\nWHERE a.CUSTOMER_ID = c.CUSTOMER_ID AND a.RESOLVED_TS = NULL -- bug\nGROUP BY c.REGION\nORDER BY n DESC;"


def test_comments_and_a_trailing_semicolon_never_create_differences():
    plain = ("SELECT c.REGION, COUNT(*) AS n FROM RAW.CUSTOMER_ALERT a, RAW.CUSTOMER c "
             "WHERE a.CUSTOMER_ID = c.CUSTOMER_ID AND a.RESOLVED_TS = NULL GROUP BY c.REGION ORDER BY n DESC")
    d = compare_logic(COMMENTED, plain)
    assert d.comparable and d.identical_text and d.changes == ()
    d2 = compare_logic(plain, COMMENTED.replace("-- bug", "/* different comment */"))
    assert d2.changes == () and d2.identical_text


def test_a_real_change_is_still_found_when_comments_are_present():
    d = compare_logic(COMMENTED, COMMENTED.replace("a.RESOLVED_TS = NULL", "a.RESOLVED_TS IS NULL"))
    assert {(c.area, c.kind) for c in d.result_affecting} == {("filter", "removed"), ("filter", "added")}
