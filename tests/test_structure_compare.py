import pytest

from copilot.services.structure_compare import (
    COMPATIBLE, INCOMPATIBLE, LOSSY, MATCH, NEEDS_CAST, ST_MISSING_SOURCE, ST_MISSING_TARGET, ST_SUGGESTED,
    compare_structures, parse_type, type_compat,
)
from tests.structures import alert, customer, fact, make


@pytest.mark.parametrize("src,tgt,level", [
    ("NUMBER(10,0)", "NUMBER(10,0)", MATCH),
    ("NUMBER(10,0)", "NUMBER(12,2)", COMPATIBLE),
    ("NUMBER(12,2)", "NUMBER(10,0)", LOSSY),
    ("NUMBER(10,0)", "NUMBER(5,0)", LOSSY),
    ("VARCHAR(10)", "VARCHAR(10)", MATCH),
    ("VARCHAR(10)", "VARCHAR(20)", COMPATIBLE),
    ("VARCHAR(20)", "VARCHAR(10)", LOSSY),
    ("DATE", "TIMESTAMP_NTZ", COMPATIBLE),
    ("TIMESTAMP_NTZ", "DATE", LOSSY),
    ("TIMESTAMP_NTZ", "TIMESTAMP_LTZ", NEEDS_CAST),
    ("VARCHAR(10)", "NUMBER(10,0)", NEEDS_CAST),
    ("VARCHAR(30)", "TIMESTAMP_NTZ", NEEDS_CAST),
    ("NUMBER(10,0)", "VARCHAR(20)", COMPATIBLE),
    ("NUMBER(10,0)", "FLOAT", COMPATIBLE),
    ("FLOAT", "NUMBER(10,2)", LOSSY),
    ("VARIANT", "NUMBER(10,0)", NEEDS_CAST),
    ("NUMBER(10,0)", "VARIANT", COMPATIBLE),
    ("BOOLEAN", "DATE", INCOMPATIBLE),
    ("GEOGRAPHY", "VARCHAR(10)", NEEDS_CAST),
])
def test_type_compatibility_rules(src, tgt, level):
    assert type_compat(src, tgt)[0] == level


def test_type_parsing_aliases():
    assert parse_type("INTEGER").family == "NUMBER" and parse_type("INTEGER").p1 == 38
    assert parse_type("TEXT").family == "TEXT" and parse_type("STRING").family == "TEXT"
    assert parse_type("TIMESTAMP_TZ").family == "TS_TZ" and parse_type("DOUBLE").family == "FLOAT"


def test_compare_real_shaped_structures():
    comp = compare_structures(alert(), fact())
    by_name = {(r.source_column or r.target_column): r for r in comp.rows}
    assert by_name["ALERT_ID"].status == MATCH and by_name["CUSTOMER_ID"].status == MATCH
    assert by_name["SEVERITY"].status == MATCH
    assert by_name["ALERT_CODE"].status in (ST_MISSING_TARGET, ST_SUGGESTED)
    assert by_name["SEVERITY_RANK"].status == ST_MISSING_SOURCE
    assert comp.counts["matched"] >= 9 and comp.counts["only_in_source"] + comp.counts["suggestions"] >= 3
    assert comp.source.endswith("RAW.CUSTOMER_ALERT") and comp.target.endswith("ANALYTICS.FACT_CUSTOMER_ALERT")
    assert comp.counts["matched"] == sum(comp.counts[k] for k in (MATCH, COMPATIBLE, NEEDS_CAST, LOSSY, INCOMPATIBLE))


def test_nullable_source_into_not_null_target_is_flagged():
    src = make("S", "A", [("ID", "NUMBER(10,0)", True)])
    tgt = make("T", "B", [("ID", "NUMBER(10,0)", False)])
    row = compare_structures(src, tgt).rows[0]
    assert row.status == MATCH and "NOT NULL" in row.nullability
    assert compare_structures(src, tgt).issues == [row]


def test_target_only_not_null_column_without_default_is_called_out():
    src = make("S", "A", [("ID", "NUMBER(10,0)", False)])
    tgt = make("T", "B", [("ID", "NUMBER(10,0)", False), ("MUST", "VARCHAR(5)", False), ("OPT", "VARCHAR(5)", True)])
    rows = {r.target_column: r for r in compare_structures(src, tgt).rows}
    assert rows["MUST"].status == ST_MISSING_SOURCE and "NOT NULL" in rows["MUST"].nullability
    assert rows["OPT"].nullability == ""


def test_name_suggestions_are_labelled_unverified_and_not_counted_as_matches():
    src = make("S", "A", [("CUSTOMER_IDENT", "NUMBER(10,0)", True)])
    tgt = make("T", "B", [("CUSTOMER_ID", "NUMBER(10,0)", True)])
    comp = compare_structures(src, tgt)
    assert comp.rows[0].status == ST_SUGGESTED and "unverified" in comp.rows[0].detail
    assert comp.counts["matched"] == 0 and comp.counts["suggestions"] == 1


def test_matching_is_case_insensitive_and_lines_are_concise():
    src = make("S", "A", [("Id", "NUMBER(10,0)", True), ("Name", "VARCHAR(50)", True)])
    tgt = make("T", "B", [("ID", "NUMBER(10,0)", True), ("NAME", "VARCHAR(10)", True), ("EXTRA", "DATE", True)])
    comp = compare_structures(src, tgt)
    lines = comp.lines()
    assert comp.counts["matched"] == 2 and comp.counts[LOSSY] == 1
    assert lines[0].startswith("Matched by name: 2") and any("LOSSY" in l for l in lines)
    assert any("EXTRA exists only in the target" in l for l in lines)


def test_identical_structures_have_no_issues():
    comp = compare_structures(customer(), customer())
    assert comp.issues == [] and comp.counts["only_in_source"] == 0 and comp.counts[MATCH] == len(customer().columns)
