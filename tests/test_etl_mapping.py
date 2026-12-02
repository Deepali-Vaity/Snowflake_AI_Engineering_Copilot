"""Source-to-target mapping: certainty marking, unmapped and uncertain columns, metadata-based notes."""
import dataclasses

import pytest

from copilot.services.etl_lineage import analyze_script
from copilot.services.etl_mapping import (
    CERT_DERIVED, CERT_DIRECT, CERT_UNCERTAIN, REVIEW_CHOICES, REVIEW_CONFIRMED, REVIEW_NONE, build_mapping,
)
from tests.etl_fixtures import FACT_LOAD, TARGET
from tests.structures import all_structures, make

ST = all_structures()


def mapping(sql, structures=ST, target=None, user_target=""):
    m = analyze_script(sql, structures).statements[0]
    return build_mapping(m, structures, target, user_target)


def row(rep, col):
    return next(r for r in rep.rows if r.target_column == col)


def test_fact_load_mapping_counts_and_nothing_is_called_confirmed():
    rep = mapping(FACT_LOAD)
    assert rep.counts() == {CERT_DIRECT: 13, CERT_DERIVED: 5, CERT_UNCERTAIN: 0, "UNMAPPED": 2}
    assert rep.target_known and rep.basis.startswith("explicit column list")
    assert all(r.review == REVIEW_NONE for r in rep.rows)
    assert not any("CONFIRM" in r.certainty.upper() for r in rep.rows)


def test_row_details_come_from_metadata_and_sql():
    r = row(mapping(FACT_LOAD), "SEVERITY_RANK")
    assert (r.target_type, r.target_nullable, r.certainty, r.kind) == ("NUMBER(1,0)", True, CERT_DERIVED, "CASE")
    assert r.source_columns == ("COPILOT_SAMPLE_DB.RAW.CUSTOMER_ALERT.SEVERITY",) and "CASE" in r.functions and r.complex
    assert row(mapping(FACT_LOAD), "ALERT_ID").source_types == ("COPILOT_SAMPLE_DB.RAW.CUSTOMER_ALERT.ALERT_ID: NUMBER(12,0)",)


def test_unmapped_target_columns_are_classified_by_what_happens_to_them():
    rep = mapping(FACT_LOAD)
    by = {u.column: u for u in rep.unmapped_target}
    assert set(by) == {"ALERT_KEY", "LOAD_TS"} and by["ALERT_KEY"].message.startswith("identity")  # identity filled by Snowflake
    assert all(u.severity == "info" for u in rep.unmapped_target)


def test_not_null_column_without_default_that_is_not_loaded_is_a_warning():
    # the fixture fact table's ALERT_KEY is identity, so only a genuinely NOT NULL, non-identity column warns
    tgt = make("ANALYTICS", "T", [("ID", "NUMBER(10,0)", False), ("NAME", "VARCHAR(10)", False), ("NOTE", "VARCHAR(10)", True, "'x'")])
    rep = mapping("INSERT INTO ANALYTICS.T (ID) SELECT a.CUSTOMER_ID FROM RAW.CUSTOMER_ALERT a", ST + [tgt])
    sev = {u.column: u.severity for u in rep.unmapped_target}
    assert sev == {"NAME": "warning", "NOTE": "info"}
    assert "NOT NULL and no default" in next(u.message for u in rep.unmapped_target if u.column == "NAME")


def test_positional_insert_maps_by_target_column_order_and_flags_name_mismatch():
    tgt = make("ANALYTICS", "P", [("A", "NUMBER(12,0)", True), ("B", "NUMBER(10,0)", True)])
    rep = mapping("INSERT INTO ANALYTICS.P SELECT a.ALERT_ID, a.CUSTOMER_ID FROM RAW.CUSTOMER_ALERT a", ST + [tgt])
    assert rep.basis.startswith("positional")
    assert [r.target_column for r in rep.rows] == ["A", "B"]
    assert all(r.certainty == CERT_UNCERTAIN and any("matched by position only" in x for x in r.reasons) for r in rep.rows)


def test_positional_insert_with_matching_names_is_not_uncertain():
    tgt = make("ANALYTICS", "P", [("ALERT_ID", "NUMBER(12,0)", True), ("CUSTOMER_ID", "NUMBER(10,0)", True)])
    rep = mapping("INSERT INTO ANALYTICS.P SELECT a.ALERT_ID, a.CUSTOMER_ID FROM RAW.CUSTOMER_ALERT a", ST + [tgt])
    assert [r.certainty for r in rep.rows] == [CERT_DIRECT, CERT_DIRECT]


def test_column_count_mismatch_is_reported_for_both_forms():
    rep = mapping(f"INSERT INTO {TARGET} (ALERT_ID, STATUS) SELECT a.ALERT_ID FROM RAW.CUSTOMER_ALERT a")
    assert any("would reject" in w for w in rep.warnings)
    tgt = make("ANALYTICS", "P", [("A", "NUMBER(12,0)", True)])
    rep2 = mapping("INSERT INTO ANALYTICS.P SELECT a.ALERT_ID, a.STATUS FROM RAW.CUSTOMER_ALERT a", ST + [tgt])
    assert any("target has 1 column" in w for w in rep2.warnings) and len(rep2.extra_outputs) == 1


def test_ambiguous_source_makes_the_mapping_uncertain_with_the_reason():
    rep = mapping(f"INSERT INTO {TARGET} (CUSTOMER_ID) SELECT CUSTOMER_ID FROM RAW.CUSTOMER_ALERT a JOIN RAW.CUSTOMER c ON a.CUSTOMER_ID = c.CUSTOMER_ID")
    r = row(rep, "CUSTOMER_ID")
    assert r.certainty == CERT_UNCERTAIN and any("several tables" in x for x in r.reasons) and rep.uncertain == [r]


def test_select_star_expansion_is_noted_but_not_uncertain_while_unknown_star_is():
    rep = mapping("CREATE TABLE ANALYTICS.T AS SELECT * FROM RAW.PRODUCT")
    assert rep.basis.startswith("the new object") and rep.counts()[CERT_UNCERTAIN] == 0 and len(rep.rows) == 9
    unknown = analyze_script("INSERT INTO T SELECT * FROM S.U", ()).statements[0]
    rep2 = build_mapping(unknown, [])
    assert rep2.rows[0].certainty == CERT_UNCERTAIN


def test_select_only_is_matched_by_name_and_always_uncertain():
    rep = mapping("SELECT a.ALERT_ID, a.STATUS, a.ZZ_NOT_IN_TARGET FROM RAW.CUSTOMER_ALERT a", user_target=TARGET, target=ST[3])
    assert rep.basis.startswith("no INSERT in the SQL")
    assert {r.target_column for r in rep.rows} == {"ALERT_ID", "STATUS"} and all(r.uncertain for r in rep.rows)
    assert [o.name for o in rep.extra_outputs] == ["ZZ_NOT_IN_TARGET"]


def test_target_column_missing_from_metadata_is_uncertain():
    rep = mapping(f"INSERT INTO {TARGET} (ALERT_ID, NOT_A_COLUMN) SELECT a.ALERT_ID, a.STATUS FROM RAW.CUSTOMER_ALERT a")
    r = row(rep, "NOT_A_COLUMN")
    assert r.certainty == CERT_UNCERTAIN and any("not found in the metadata" in x for x in r.reasons)


def test_without_target_metadata_the_target_is_not_known_and_types_are_blank():
    rep = mapping("INSERT INTO ANALYTICS.NEW_T (X) SELECT a.ALERT_ID FROM RAW.CUSTOMER_ALERT a")
    assert not rep.target_known and row(rep, "X").target_type == "" and rep.unmapped_target == []


def test_constants_are_derived_not_uncertain():
    r = row(mapping(f"INSERT INTO {TARGET} (STATUS) SELECT 'NEW' FROM RAW.CUSTOMER_ALERT a"), "STATUS")
    assert r.certainty == CERT_DERIVED and r.source_columns == () and r.kind == "CONSTANT"


# ------------------------------------------------------------------------- metadata-derived notes
def test_type_narrowing_family_change_and_nullability_notes():
    src = make("RAW", "SRC", [("K", "NUMBER(10,0)", False), ("TXT", "VARCHAR(100)", True), ("N", "NUMBER(12,4)", True), ("D", "VARCHAR(10)", True)])
    tgt = make("ANALYTICS", "TGT", [("K", "NUMBER(10,0)", False), ("TXT", "VARCHAR(20)", False), ("N", "NUMBER(12,2)", True), ("D", "DATE", True)])
    rep = mapping("INSERT INTO ANALYTICS.TGT (K, TXT, N, D) SELECT K, TXT, N, D FROM RAW.SRC", [src, tgt])
    notes = {r.target_column: " ".join(r.type_notes) for r in rep.rows}
    assert notes["K"] == ""
    assert "shorter than source VARCHAR(100)" in notes["TXT"] and "nullable but the target column is NOT NULL" in notes["TXT"]
    assert "scale 2 is smaller than source scale 4" in notes["N"]
    assert "type changes from VARCHAR(10) to DATE" in notes["D"]


def test_identity_target_columns_do_not_trigger_the_not_null_note():
    src = make("RAW", "SRC", [("K", "NUMBER(10,0)", True)])
    tgt = make("ANALYTICS", "TGT", [("K", "NUMBER(10,0)", False)], identity=("K",))
    assert row(mapping("INSERT INTO ANALYTICS.TGT (K) SELECT K FROM RAW.SRC", [src, tgt]), "K").type_notes == ()


def test_same_family_widening_has_no_note():
    src = make("RAW", "SRC", [("TXT", "VARCHAR(10)", False)])
    tgt = make("ANALYTICS", "TGT", [("TXT", "VARCHAR(50)", True)])
    assert row(mapping("INSERT INTO ANALYTICS.TGT (TXT) SELECT TXT FROM RAW.SRC", [src, tgt]), "TXT").type_notes == ()


# ----------------------------------------------------------------------------------- source columns
def test_unused_source_columns_note_whether_they_appear_in_a_join_or_filter():
    rep = mapping(FACT_LOAD)
    used = {(t.split(".")[-1], c): flag for t, c, flag in rep.unused_source}
    assert used[("CUSTOMER", "FULL_NAME")] is False and used[("CUSTOMER", "CUSTOMER_ID")] is True      # CUSTOMER_ID only appears in the join
    assert ("CUSTOMER_ALERT", "ALERT_ID") not in used                                                  # mapped, so not listed


# ------------------------------------------------------------------------------------------ MERGE
def test_merge_update_and_insert_branches_are_combined_per_target_column():
    sql = ("MERGE INTO ANALYTICS.FACT_CUSTOMER_ALERT t USING (SELECT ALERT_ID, SEVERITY FROM RAW.CUSTOMER_ALERT) s ON t.ALERT_ID = s.ALERT_ID "
           "WHEN MATCHED THEN UPDATE SET t.SEVERITY = UPPER(s.SEVERITY) WHEN NOT MATCHED THEN INSERT (ALERT_ID, SEVERITY) VALUES (s.ALERT_ID, s.SEVERITY)")
    rep = mapping(sql)
    assert [r.target_column for r in rep.rows] == ["SEVERITY", "ALERT_ID"] and rep.basis.startswith("MERGE")
    sev = row(rep, "SEVERITY")
    assert "UPDATE: UPPER" in sev.transformation and "INSERT: " in sev.transformation and sev.kind == "MULTIPLE"


# ----------------------------------------------------------------------------- reviewer decisions
def test_review_vocabulary_is_a_person_s_decision():
    assert REVIEW_CHOICES == (REVIEW_NONE, REVIEW_CONFIRMED, "Rejected by reviewer")
    rep = mapping(FACT_LOAD)
    r = dataclasses.replace(row(rep, "ALERT_ID"), review=REVIEW_CONFIRMED)
    assert r.certainty == CERT_DIRECT       # a reviewer decision never rewrites the inferred certainty


def test_non_load_statement_gives_a_warning_not_rows():
    from copilot.services.etl_lineage import EtlModel
    rep = build_mapping(EtlModel(sql="x", error="not a load"), [])
    assert rep.rows == [] and rep.warnings == ["not a load"]


@pytest.mark.parametrize("sql", [FACT_LOAD])
def test_complex_rows_include_uncertain_and_complex_only(sql):
    rep = mapping(sql)
    assert [r.target_column for r in rep.complex_rows] == ["SEVERITY_RANK"]
