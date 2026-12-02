"""Prompt construction for the Claude Handoff Center."""
import re
from typing import Any

import pytest

from config.settings import PROJECT_ROOT
from copilot.services.handoff_templates import (
    MODULE_WORKFLOWS, TEMPLATES, get_template, workflow_keys,
)
from copilot.services.metadata_service import ColumnInfo, LineageEdge, Snapshot, TableInfo
from copilot.services.prompt_builder import MetadataContext, PromptBuilder, metadata_from_snapshot
from copilot.services.prompt_service import (
    END_MARKER, RESPONSE_SECTIONS, PromptError, PromptService, SensitiveContentError,
)

REQUIRED = ["SQL_GENERATION", "SQL_EXPLANATION", "SQL_OPTIMIZATION", "ETL_MAPPING", "ETL_DOCUMENTATION",
            "DQ_INVESTIGATION", "RCA", "SQL_MIGRATION", "TEST_GENERATION", "LOG_ANALYSIS"]
SECTIONS = ["## 1. Persona", "## 2. Business context", "## 3. Task", "## 4. Input data",
            "## 5. Source metadata", "## 6. Target metadata", "## 7. Technical constraints",
            "## 8. Expected format", "## 9. Validation requirements"]


@pytest.fixture
def builder():
    return PromptBuilder(PromptService(PROJECT_ROOT / "prompts"))


def minimal_inputs(key):
    return {s.name: f"sample {s.name} text" for s in get_template(key).inputs if s.required}


def snapshot():
    snap = Snapshot(database="DB1", retrieved_at="2026-01-01T00:00:00+00:00")
    snap.tables = [TableInfo("RAW", "CUSTOMER", "BASE TABLE", 2010, 1, "", "", ""),
                   TableInfo("ANALYTICS", "FACT", "BASE TABLE", 15062, 1, "", "", "")]
    snap.columns = [ColumnInfo("RAW", "CUSTOMER", "CUSTOMER_ID", 1, "NUMBER", False, None, 10, 0, "", ""),
                    ColumnInfo("RAW", "CUSTOMER", "EMAIL", 2, "TEXT", True, 150, None, None, "", ""),
                    ColumnInfo("ANALYTICS", "FACT", "CUSTOMER_ID", 1, "NUMBER", True, None, 10, 0, "", "")]
    snap.lineage = [LineageEdge("RAW.CUSTOMER", "CUSTOMER_ID", "ANALYTICS.FACT", "CUSTOMER_ID",
                                "name_match", "low", "guess"),
                    LineageEdge("RAW.OTHER", "X", "RAW.OTHER2", "X", "view_definition", "high")]
    return snap


def test_all_required_workflows_exist():
    # the ten from Phase 3, plus SQL_REVIEW added in Phase 5
    assert set(REQUIRED) | {"SQL_REVIEW"} == set(workflow_keys()) and len(TEMPLATES) == 11


@pytest.mark.parametrize("key", REQUIRED)
def test_every_prompt_has_all_eight_quality_sections_in_order(builder, key):
    tpl = get_template(key)
    p = builder.build(key, minimal_inputs(key))
    positions = [p.text.index(s) for s in SECTIONS]
    assert positions == sorted(positions)                       # all present, in order
    assert tpl.persona in p.text and tpl.task in p.text         # persona and task
    assert "Automotive customer-alert" in p.text                # business context
    assert "Snowflake SQL syntax" in p.text                     # technical constraints
    for s in RESPONSE_SECTIONS:                                 # expected format
        assert f"## {s}" in p.text
    assert END_MARKER in p.text and f"HANDOFF-ID: {p.handoff_id}" in p.text
    assert "parse as valid Snowflake SQL" in p.text             # validation requirements
    for line in tpl.result_format:
        assert line in p.text


@pytest.mark.parametrize("key", REQUIRED)
def test_requirement_is_required(builder, key):
    with pytest.raises(PromptError):
        builder.build(key, {"requirement": "   "})


def test_user_inputs_preserved_verbatim_even_with_code_fences(builder):
    nasty = "line1\n```sql\nselect 1;\n```\n  indented   <tag> & 'quotes' $x"
    p = builder.build("SQL_EXPLANATION", {"requirement": "explain", "sql": nasty})
    assert nasty in p.text
    # the wrapper fence is longer than any backtick run inside the input, so it cannot be broken out of
    m = re.search(r"(`{4,})text\nline1", p.text)
    assert m is not None


def test_each_workflow_adds_its_own_inputs(builder):
    p = builder.build("SQL_MIGRATION", {"requirement": "convert", "source_dialect": "Oracle",
                                        "source_sql": "SELECT SYSDATE FROM DUAL"})
    assert "### Source dialect" in p.text and "Oracle" in p.text and "SELECT SYSDATE FROM DUAL" in p.text


def test_missing_workflow_specific_required_input_rejected(builder):
    with pytest.raises(PromptError, match="Source SQL"):
        builder.build("SQL_MIGRATION", {"requirement": "x", "source_dialect": "Oracle"})


def test_unknown_workflow_and_unexpected_input_rejected(builder):
    with pytest.raises(PromptError):
        builder.build("NOPE", {"requirement": "x"})
    with pytest.raises(PromptError, match="Unexpected"):
        builder.build("SQL_GENERATION", {"requirement": "x", "surprise": "y"})


def test_metadata_from_real_snapshot_rendered_as_structure_only(builder):
    ctx = metadata_from_snapshot(snapshot(), ["RAW.CUSTOMER"], ["ANALYTICS.FACT"])
    p = builder.build("ETL_MAPPING", {"requirement": "map"}, ctx)
    assert "### DB1.RAW.CUSTOMER (BASE TABLE, ~2010 rows (Snowflake table metadata))" in p.text
    assert "| CUSTOMER_ID | NUMBER(10,0) | NO |" in p.text
    assert "| EMAIL | VARCHAR(150) | YES |" in p.text
    assert "### DB1.ANALYTICS.FACT" in p.text
    assert "Live Snowflake INFORMATION_SCHEMA, retrieved 2026-01-01" in p.text
    assert "RAW.CUSTOMER.CUSTOMER_ID -> ANALYTICS.FACT.CUSTOMER_ID [name_match, low]" in p.text
    assert "RAW.OTHER" not in p.text                              # unrelated lineage excluded
    assert p.metadata_tables == ("RAW.CUSTOMER", "ANALYTICS.FACT") and p.metadata_origin == \
        "snowflake_information_schema"
    assert p.warnings == ()


def test_unknown_table_in_metadata_selection_is_an_error_not_invented():
    with pytest.raises(PromptError, match="not in the loaded"):
        metadata_from_snapshot(snapshot(), ["RAW.NOT_THERE"], [])


def test_missing_metadata_is_stated_and_warned(builder):
    p = builder.build("ETL_MAPPING", {"requirement": "map"})
    assert "None supplied. State the assumptions" in p.text
    assert any("source metadata" in w for w in p.warnings) and any("target metadata" in w for w in p.warnings)
    p2 = builder.build("LOG_ANALYSIS", {"requirement": "r", "log_text": "ERROR x"})
    assert "(Not required for this workflow.)" in p2.text and p2.warnings == ()


def test_manual_metadata_is_labelled_unverified(builder):
    ctx = MetadataContext(manual_text="CUSTOMER(id, name)", origin="manual")
    p = builder.build("SQL_GENERATION", {"requirement": "x"}, ctx)
    assert "Entered manually by the user; not verified against Snowflake." in p.text
    assert p.metadata_origin == "manual"


def test_column_budget_truncates_and_warns(builder):
    snap = Snapshot(database="D", retrieved_at="t")
    snap.tables = [TableInfo("S", "WIDE", "BASE TABLE", None, None, "", "", "")]
    snap.columns = [ColumnInfo("S", "WIDE", f"C{i}", i, "NUMBER", True, None, 10, 0, "", "") for i in range(1, 401)]
    ctx = metadata_from_snapshot(snap, ["S.WIDE"], [])
    assert ctx.truncated and len(ctx.source[0].columns) == 300
    assert any("truncated" in w for w in builder.build("SQL_GENERATION", {"requirement": "x"}, ctx).warnings)


@pytest.mark.parametrize("where", ["requirement", "context", "metadata"])
def test_credentials_blocked_everywhere_without_echoing_them(builder, where):
    secret = "password=Hunter2!"
    kwargs: dict[str, Any] = {"inputs": {"requirement": "ok"}}      # mixed value types on purpose
    if where == "requirement":
        kwargs["inputs"] = {"requirement": f"connect with {secret}"}
    elif where == "context":
        kwargs["business_context"] = f"ctx {secret}"
    else:
        kwargs["metadata"] = MetadataContext(manual_text=f"conn {secret}", origin="manual")
    with pytest.raises(SensitiveContentError) as ei:
        builder.build("SQL_GENERATION", **kwargs)
    assert "Hunter2" not in str(ei.value)


def test_custom_business_context_replaces_default(builder):
    p = builder.build("SQL_GENERATION", {"requirement": "x"}, business_context="Retail returns analytics")
    assert "Retail returns analytics" in p.text and "Automotive customer-alert" not in p.text


def test_handoff_ids_unique_and_prompt_hash_stable(builder):
    a = builder.build("SQL_GENERATION", {"requirement": "x"}, handoff_id="hand-aaaaaaaaaaaa")
    b = builder.build("SQL_GENERATION", {"requirement": "x"}, handoff_id="hand-aaaaaaaaaaaa")
    c = builder.build("SQL_GENERATION", {"requirement": "x"})
    assert a.sha256 == hashlib_sha(a.text) and a.handoff_id != c.handoff_id
    assert b.handoff_id == a.handoff_id


def hashlib_sha(text):
    import hashlib
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def test_oversized_prompt_warns(builder):
    p = builder.build("LOG_ANALYSIS", {"requirement": "r", "log_text": "x" * 50_000})
    assert any("characters" in w for w in p.warnings)
    with pytest.raises(PromptError, match="longer than"):
        builder.build("LOG_ANALYSIS", {"requirement": "r", "log_text": "x" * 100_001})


def test_module_workflow_mapping_points_at_real_workflows():
    assert set(MODULE_WORKFLOWS.values()) <= set(TEMPLATES)
