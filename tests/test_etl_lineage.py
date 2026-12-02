"""SQLGlot-based ETL structure: tables, aliases, columns, joins, filters, transformations and column lineage."""
import pytest

from copilot.services.etl_lineage import (
    KIND_AGG, KIND_CASE, KIND_CAST, KIND_CONST, KIND_DIRECT, KIND_EXPR, KIND_FUNCTION, KIND_RENAME, KIND_STAR, KIND_SUBQ, KIND_WINDOW,
    STMT_CTAS, STMT_INSERT, STMT_MERGE, STMT_SELECT, STMT_VIEW, analyze_script, analyze_statement,
)
from tests.etl_fixtures import FACT_LOAD
from tests.structures import all_structures

ST = all_structures()


def one(sql, structures=ST):
    s = analyze_script(sql, structures)
    assert s.parse_ok, s.error
    return s.statements[0]


def out(m, name):
    return next(o for o in m.outputs if o.name == name)


def srcs(o):
    return sorted(".".join(s.text.split(".")[-2:]) for s in o.sources)


# ------------------------------------------------------------------- the statement and its tables
def test_insert_select_target_columns_tables_and_aliases():
    m = one(FACT_LOAD)
    assert m.kind == STMT_INSERT and m.target == "ANALYTICS.FACT_CUSTOMER_ALERT" and len(m.target_columns) == 18 and not m.positional
    roles = {(t.role, t.name.split(".")[-1]) for t in m.tables}
    assert {("source", "CUSTOMER_ALERT"), ("source", "CUSTOMER"), ("source", "PRODUCT"), ("target", "FACT_CUSTOMER_ALERT")} <= roles
    assert dict(m.table_aliases) == {"A": "COPILOT_SAMPLE_DB.RAW.CUSTOMER_ALERT", "C": "COPILOT_SAMPLE_DB.RAW.CUSTOMER",
                                     "P": "COPILOT_SAMPLE_DB.RAW.PRODUCT"}


def test_non_load_statements_are_listed_not_modelled():
    s = analyze_script(FACT_LOAD, ST)
    assert [k for k, _ in s.other] == ["TRUNCATE"] and len(s.statements) == 1


def test_script_with_nothing_to_map_is_an_error():
    s = analyze_script("TRUNCATE TABLE RAW.CUSTOMER", ST)
    assert not s.parse_ok and "No data-loading statement" in s.error


@pytest.mark.parametrize("sql", ["", "   ", "SELEC x FROM"])
def test_empty_or_broken_sql_is_reported(sql):
    assert not analyze_script(sql, ST).parse_ok


def test_insert_values_has_no_lineage():
    m = analyze_statement("INSERT INTO RAW.PRODUCT (PRODUCT_ID) VALUES (1)", ST)
    assert m.kind == "OTHER" and "no column lineage" in m.error


# --------------------------------------------------------------------------------- joins and filters
def test_joins_are_identified_with_kind_condition_and_key_columns():
    j = one(FACT_LOAD).joins
    assert [(x.kind, x.alias, x.condition, x.right_columns) for x in j] == [
        ("INNER", "C", "a.CUSTOMER_ID = c.CUSTOMER_ID", ("CUSTOMER_ID",)), ("LEFT", "P", "c.PRODUCT_ID = p.PRODUCT_ID", ("PRODUCT_ID",))]
    assert all(x.linked for x in j)


@pytest.mark.parametrize("sql,kind,linked", [
    ("SELECT a.ALERT_ID FROM RAW.CUSTOMER_ALERT a, RAW.CUSTOMER c WHERE a.CUSTOMER_ID = c.CUSTOMER_ID", "COMMA", False),
    ("SELECT a.ALERT_ID FROM RAW.CUSTOMER_ALERT a CROSS JOIN RAW.CUSTOMER c", "CROSS", True),
    ("SELECT a.ALERT_ID FROM RAW.CUSTOMER_ALERT a FULL OUTER JOIN RAW.CUSTOMER c ON a.CUSTOMER_ID = c.CUSTOMER_ID", "FULL", True),
    ("SELECT a.ALERT_ID FROM RAW.CUSTOMER_ALERT a JOIN RAW.CUSTOMER c USING (CUSTOMER_ID)", "INNER", True),
])
def test_join_kinds(sql, kind, linked):
    j = one(sql).joins[0]
    assert j.kind == kind and j.linked is linked


def test_filters_where_having_qualify_are_separated():
    m = one("SELECT CUSTOMER_ID, COUNT(*) n FROM RAW.CUSTOMER_ALERT WHERE SEVERITY = 'HIGH' GROUP BY CUSTOMER_ID HAVING COUNT(*) > 2 "
            "QUALIFY ROW_NUMBER() OVER (ORDER BY CUSTOMER_ID) < 5")
    assert [(f.clause) for f in m.filters] == ["WHERE", "HAVING", "QUALIFY"] and m.group_by == ("CUSTOMER_ID",)


def test_no_filter_no_join():
    m = one("SELECT CUSTOMER_ID FROM RAW.CUSTOMER")
    assert m.filters == () and m.joins == ()


# ------------------------------------------------------------------------------ transformation kinds
def test_each_output_is_classified():
    m = one(FACT_LOAD)
    assert out(m, "ALERT_ID").kind == KIND_DIRECT and srcs(out(m, "ALERT_ID")) == ["CUSTOMER_ALERT.ALERT_ID"]
    assert out(m, "ALERT_DATE").kind == KIND_FUNCTION and out(m, "ALERT_DATE").functions == ("TO_DATE",)
    assert m.outputs[7].kind == KIND_CASE and m.outputs[7].complex and "CASE" in m.outputs[7].functions
    assert "IFF" not in m.outputs[7].functions
    hours = m.outputs[11]                 # outputs keep the SELECT's names; the target names come from the column list
    assert hours.kind == KIND_FUNCTION and srcs(hours) == ["CUSTOMER_ALERT.ALERT_TS", "CUSTOMER_ALERT.RESOLVED_TS"]
    assert m.outputs[10].kind == KIND_EXPR


@pytest.mark.parametrize("expr,kind", [
    ("a.SEVERITY AS x", KIND_RENAME), ("a.ALERT_ID::VARCHAR AS x", KIND_CAST), ("'N/A' AS x", KIND_CONST), ("1 AS x", KIND_CONST),
    ("CURRENT_TIMESTAMP() AS x", KIND_CONST), ("COUNT(*) AS x", KIND_AGG), ("SUM(a.ODOMETER_KM) AS x", KIND_AGG),
    ("ROW_NUMBER() OVER (ORDER BY a.ALERT_TS) AS x", KIND_WINDOW), ("(SELECT MAX(c.REGION) FROM RAW.CUSTOMER c) AS x", KIND_SUBQ),
    ("a.ODOMETER_KM * 2 AS x", KIND_EXPR), ("COALESCE(a.SEVERITY, 'NONE') AS x", KIND_FUNCTION), ("IFF(a.ODOMETER_KM > 0, 1, 0) AS x", KIND_CASE),
])
def test_kind_classification(expr, kind):
    assert one(f"SELECT {expr} FROM RAW.CUSTOMER_ALERT a").outputs[0].kind == kind


def test_column_aliases_and_function_names_are_as_written_in_snowflake():
    m = one("SELECT TO_DATE(a.ALERT_TS) AS d, UPPER(a.SEVERITY) AS s FROM RAW.CUSTOMER_ALERT a")
    assert dict(m.column_aliases) == {"D": "TO_DATE(a.ALERT_TS)", "S": "UPPER(a.SEVERITY)"}
    assert m.outputs[0].functions == ("TO_DATE",)


def test_an_alias_equal_to_the_column_name_is_not_listed_but_a_rename_is():
    assert one("SELECT a.SEVERITY AS severity FROM RAW.CUSTOMER_ALERT a").column_aliases == ()
    assert one("SELECT a.SEVERITY AS sev FROM RAW.CUSTOMER_ALERT a").column_aliases == (("SEV", "a.SEVERITY"),)


# ------------------------------------------------------------------------------------ column lineage
def test_unqualified_column_is_resolved_with_metadata_when_unique():
    o = one("SELECT FULL_NAME FROM RAW.CUSTOMER c JOIN RAW.CUSTOMER_ALERT a ON a.CUSTOMER_ID = c.CUSTOMER_ID").outputs[0]
    assert srcs(o) == ["CUSTOMER.FULL_NAME"] and o.reasons == ()


def test_ambiguous_unqualified_column_lists_both_sources_and_explains():
    o = one("SELECT CUSTOMER_ID FROM RAW.CUSTOMER_ALERT a JOIN RAW.CUSTOMER c ON a.CUSTOMER_ID = c.CUSTOMER_ID").outputs[0]
    assert srcs(o) == ["CUSTOMER.CUSTOMER_ID", "CUSTOMER_ALERT.CUSTOMER_ID"] and any("several tables" in r for r in o.reasons)


def test_unqualified_column_without_metadata_is_flagged_not_guessed():
    o = analyze_script("SELECT X FROM T1 a JOIN T2 b ON a.K = b.K", ()).statements[0].outputs[0]
    assert o.sources == () and any("could not be assigned" in r for r in o.reasons)


def test_single_table_without_metadata_is_assumed_but_flagged():
    o = analyze_script("SELECT X FROM S.T1", ()).statements[0].outputs[0]
    assert [s.column for s in o.sources] == ["X"] and o.sources[0].table == "S.T1"
    assert any("not confirmed by metadata" in r for r in o.reasons)


def test_unknown_alias_is_reported():
    o = one("SELECT z.ALERT_ID FROM RAW.CUSTOMER_ALERT a").outputs[0]
    assert o.sources == () and any("alias Z" in r for r in o.reasons)


def test_column_missing_from_metadata_is_flagged():
    o = one("SELECT a.NOPE FROM RAW.CUSTOMER_ALERT a").outputs[0]
    assert any("was not found in the metadata" in r for r in o.reasons)


def test_cte_lineage_is_traced_to_base_tables_through_the_cte():
    m = one("INSERT INTO ANALYTICS.FACT_CUSTOMER_ALERT (ALERT_ID, REGION) WITH x AS (SELECT a.ALERT_ID, c.REGION AS rg "
            "FROM RAW.CUSTOMER_ALERT a JOIN RAW.CUSTOMER c ON a.CUSTOMER_ID = c.CUSTOMER_ID) SELECT ALERT_ID, rg FROM x")
    assert m.ctes == ("X",)
    assert [(s.text, s.via) for s in m.outputs[1].sources] == [("COPILOT_SAMPLE_DB.RAW.CUSTOMER.REGION", "X")]
    assert srcs(m.outputs[0]) == ["CUSTOMER_ALERT.ALERT_ID"] and any(t.role == "cte" for t in m.tables)


def test_derived_table_lineage():
    o = one("SELECT d.rg FROM (SELECT c.REGION AS rg FROM RAW.CUSTOMER c) d").outputs[0]
    assert srcs(o) == ["CUSTOMER.REGION"]


def test_select_star_is_expanded_from_metadata():
    m = one("CREATE TABLE ANALYTICS.T AS SELECT * FROM RAW.PRODUCT")
    assert m.kind == STMT_CTAS and [o.name for o in m.outputs][:3] == ["PRODUCT_ID", "MODEL_CODE", "MODEL_NAME"]
    assert all(o.kind == KIND_DIRECT and any("expanded from SELECT *" in r for r in o.reasons) for o in m.outputs)


def test_select_star_without_metadata_stays_unknown():
    o = analyze_script("INSERT INTO T SELECT * FROM S.U", ()).statements[0].outputs[0]
    assert o.kind == KIND_STAR and any("no metadata" in r for r in o.reasons)


def test_qualified_star_expands_only_that_table():
    m = one("SELECT c.* FROM RAW.CUSTOMER_ALERT a JOIN RAW.CUSTOMER c ON a.CUSTOMER_ID = c.CUSTOMER_ID")
    assert {s.text.split(".")[2] for o in m.outputs for s in o.sources} == {"CUSTOMER"}


def test_union_branches_contribute_sources_to_the_same_column():
    m = one("INSERT INTO ANALYTICS.T (K) SELECT CUSTOMER_ID FROM RAW.CUSTOMER UNION ALL SELECT CUSTOMER_ID FROM RAW.CUSTOMER_ALERT")
    assert m.union_branches == 2 and srcs(m.outputs[0]) == ["CUSTOMER.CUSTOMER_ID", "CUSTOMER_ALERT.CUSTOMER_ID"]
    assert any("2 UNION branches" in r for r in m.outputs[0].reasons) and m.outputs[0].complex


def test_scalar_subquery_output_is_flagged():
    o = one("SELECT (SELECT MAX(c.REGION) FROM RAW.CUSTOMER c) AS x FROM RAW.CUSTOMER_ALERT a").outputs[0]
    assert o.kind == KIND_SUBQ and any("subquery" in r for r in o.reasons)


def test_unnamed_expression_is_only_uncertain_without_a_column_list():
    no_list = one("INSERT INTO ANALYTICS.FACT_CUSTOMER_ALERT SELECT a.ALERT_ID + 1 FROM RAW.CUSTOMER_ALERT a").outputs[0]
    assert any("unnamed expression" in r for r in no_list.reasons)
    listed = one("INSERT INTO ANALYTICS.FACT_CUSTOMER_ALERT (ALERT_ID) SELECT a.ALERT_ID + 1 FROM RAW.CUSTOMER_ALERT a").outputs[0]
    assert not any("unnamed expression" in r for r in listed.reasons)


# ------------------------------------------------------------------------------------- statement kinds
def test_insert_without_column_list_is_positional():
    m = one("INSERT INTO ANALYTICS.FACT_CUSTOMER_ALERT SELECT a.ALERT_ID FROM RAW.CUSTOMER_ALERT a")
    assert m.positional and m.target_columns == ()


def test_create_view_with_column_list():
    m = one("CREATE VIEW ANALYTICS.V (C1, C2) AS SELECT a.ALERT_ID, a.STATUS FROM RAW.CUSTOMER_ALERT a")
    assert m.kind == STMT_VIEW and m.target_columns == ("C1", "C2")


def test_plain_select_has_no_target():
    m = one("SELECT a.ALERT_ID FROM RAW.CUSTOMER_ALERT a")
    assert m.kind == STMT_SELECT and m.target == ""


MERGE = ("MERGE INTO ANALYTICS.FACT_CUSTOMER_ALERT t USING (SELECT ALERT_ID, SEVERITY FROM RAW.CUSTOMER_ALERT) s ON t.ALERT_ID = s.ALERT_ID "
         "WHEN MATCHED AND s.SEVERITY IS NOT NULL THEN UPDATE SET t.SEVERITY = UPPER(s.SEVERITY) "
         "WHEN NOT MATCHED THEN INSERT (ALERT_ID, SEVERITY) VALUES (s.ALERT_ID, s.SEVERITY)")


def test_merge_keys_updates_inserts_and_conditions():
    m = one(MERGE)
    assert m.kind == STMT_MERGE and m.target == "ANALYTICS.FACT_CUSTOMER_ALERT" and m.merge_keys == ("ALERT_ID",)
    assert [(o.name, o.origin, o.kind) for o in m.outputs] == [("SEVERITY", "merge_update", KIND_FUNCTION), ("ALERT_ID", "merge_insert", KIND_DIRECT),
                                                                ("SEVERITY", "merge_insert", KIND_DIRECT)]
    assert all(srcs(o) in (["CUSTOMER_ALERT.SEVERITY"], ["CUSTOMER_ALERT.ALERT_ID"]) for o in m.outputs)
    assert [f.clause for f in m.filters] == ["MERGE ON", "WHEN MATCHED AND"]


# ---------------------------------------------------------------------------------------- false positives
def test_qualified_columns_are_never_called_ambiguous():
    o = one("SELECT a.CUSTOMER_ID FROM RAW.CUSTOMER_ALERT a JOIN RAW.CUSTOMER c ON a.CUSTOMER_ID = c.CUSTOMER_ID").outputs[0]
    assert srcs(o) == ["CUSTOMER_ALERT.CUSTOMER_ID"] and o.reasons == ()


def test_a_simple_copy_is_not_complex():
    assert not any(o.complex for o in one("SELECT a.ALERT_ID, a.STATUS FROM RAW.CUSTOMER_ALERT a").outputs)


def test_pick_prefers_the_statement_that_loads_the_requested_target():
    s = analyze_script("INSERT INTO ANALYTICS.A (X) SELECT 1 FROM RAW.CUSTOMER; INSERT INTO ANALYTICS.B (X) SELECT 2 FROM RAW.CUSTOMER", ST)
    assert s.pick("ANALYTICS.B").target == "ANALYTICS.B" and s.pick().target == "ANALYTICS.A" and s.pick("ANALYTICS.ZZ").target == "ANALYTICS.A"
