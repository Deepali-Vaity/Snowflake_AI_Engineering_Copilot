"""Headless UI smoke test of the SQL Optimizer page (Streamlit AppTest, fake Snowflake, no network)."""
from streamlit.testing.v1 import AppTest

from tests.optimizer_fixtures import OPT_ORIGINAL, OPT_REWRITE


def _script():
    import sys
    from pathlib import Path
    import tempfile
    sys.path[:0] = [str(Path.cwd()), str(Path.cwd() / "src")]
    from config.settings import PROJECT_ROOT, load_settings
    from copilot.services.artifact_service import ArtifactService
    from copilot.services.audit_service import AuditService
    from copilot.services.file_service import FileService
    from copilot.services.handoff_service import HandoffCenterService
    from copilot.services.metadata_service import MetadataService
    from copilot.services.prompt_builder import PromptBuilder
    from copilot.services.prompt_service import PromptService
    from copilot.services.query_history_service import QueryHistoryService
    from copilot.services.response_validator import ResponseValidator
    from copilot.services.snowflake_service import SnowflakeService
    from copilot.services.sql_developer_service import SqlDeveloperService
    from copilot.services.sql_optimizer_service import SqlOptimizerService
    from copilot.services.sql_review_service import SqlReviewService
    from copilot.ui import sql_optimizer
    from tests.fake_snowflake import FakeConn
    from tests.structures import all_structures
    import streamlit as st

    if "svc" not in st.session_state:
        tmp = Path(tempfile.mkdtemp())
        env = {"SNOWFLAKE_ACCOUNT": "a", "SNOWFLAKE_USER": "u", "SNOWFLAKE_PASSWORD": "pw", "SNOWFLAKE_ROLE": "R"}
        settings = load_settings(env=env, load_dotenv_file=False)
        conn = FakeConn(all_structures())
        sf = SnowflakeService(settings, connect_fn=lambda **k: conn)
        audit = AuditService(tmp / "audit")
        hc = HandoffCenterService(PromptBuilder(PromptService(PROJECT_ROOT / "prompts")), ResponseValidator(),
                                  ArtifactService(tmp / "out"), audit)
        sd = SqlDeveloperService(MetadataService(sf), sf, hc, audit)
        rev = SqlReviewService(sd, hc, audit)
        st.session_state["svc"] = {"settings": settings, "snowflake": sf, "audit": audit, "files": FileService(5, tmp),
                                   "handoff": hc, "sqldev": sd, "sqlreview": rev,
                                   "sqloptimizer": SqlOptimizerService(rev, QueryHistoryService(sf), sd, hc, audit)}
    sql_optimizer.render(st.session_state["svc"])


def _texts(at):
    return " ".join(str(e.value) for coll in (at.markdown, at.info, at.warning, at.success, at.error, at.caption) for e in coll)


def test_page_renders_with_disclaimer_and_no_exceptions():
    at = AppTest.from_function(_script, default_timeout=60).run()
    assert not at.exception, [e.value for e in at.exception]
    assert "A structurally simpler query is not necessarily faster. Performance must be measured using actual Snowflake execution evidence." in _texts(at)
    assert [t.label for t in at.tabs][:5] == ["1 · Analyze", "2 · Prompt", "3 · Optimized SQL", "4 · Verify and measure", "5 · Report"]


def test_analyze_compare_and_report_flow():
    at = AppTest.from_function(_script, default_timeout=60).run()
    at.text_area(key="sqlo_sql").set_value(OPT_ORIGINAL).run()
    next(b for b in at.button if b.label == "Analyze").click().run()
    assert not at.exception, [e.value for e in at.exception]
    assert "Complexity index" in [m.label for m in at.metric]
    # optimized SQL entered manually (no reply validation)
    at.radio(key="sqlo_mode").set_value("Enter optimized SQL myself (no reply validation)").run()
    at.text_area(key="sqlo_own").set_value(OPT_REWRITE).run()
    next(b for b in at.button if b.label == "Compare with the original").click().run()
    assert not at.exception, [e.value for e in at.exception]
    assert any(e.label.startswith("Changed filters") for e in at.expander)
    # nothing executed and no measurement claimed
    assert at.session_state["sqlo_cmp"].optimized_sql == OPT_REWRITE
    assert "sqlo_meas" not in at.session_state
    # the report tab shows the no-measurement statement (preview markdown)
    assert any("No performance measurement was taken" in str(m.value) for m in at.markdown)
