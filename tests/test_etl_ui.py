"""Headless UI smoke test of the ETL Documentation page (Streamlit AppTest, fake Snowflake, no network)."""
from streamlit.testing.v1 import AppTest

from tests.etl_fixtures import FACT_LOAD


def _script():
    import sys
    import tempfile
    from pathlib import Path
    sys.path[:0] = [str(Path.cwd()), str(Path.cwd() / "src")]
    import streamlit as st
    from config.settings import load_settings
    from copilot.services.file_service import FileService
    from copilot.services.snowflake_service import SnowflakeService
    from copilot.ui import etl_documentation
    from tests.etl_fixtures import ENV, build_etl

    if "svc" not in st.session_state:
        tmp = Path(tempfile.mkdtemp())
        etl, conn, audit = build_etl(tmp)
        settings = load_settings(env=ENV, load_dotenv_file=False)
        sf = SnowflakeService(settings, connect_fn=lambda **k: conn)
        st.session_state["svc"] = {"settings": settings, "snowflake": sf, "audit": audit, "files": FileService(5, tmp), "etl": etl}
    etl_documentation.render(st.session_state["svc"])


def texts(at):
    return " ".join(str(e.value) for coll in (at.markdown, at.info, at.warning, at.success, at.error, at.caption) for e in coll)


def run_analysis():
    at = AppTest.from_function(_script, default_timeout=60).run()
    at.text_area(key="etld_sql").set_value(FACT_LOAD).run()
    at.text_area(key="etld_req").set_value("Load alert facts for reporting.").run()
    next(b for b in at.button if b.label == "Analyze SQL and read metadata").click().run()
    return at


def test_page_renders_with_the_inference_notice_and_no_exceptions():
    at = AppTest.from_function(_script, default_timeout=60).run()
    assert not at.exception, [e.value for e in at.exception]
    assert "Inferred mappings are not confirmed mappings." in texts(at)
    assert [t.label for t in at.tabs] == ["1 · Inputs", "2 · Parsed SQL", "3 · Mapping", "4 · Claude handoff", "5 · Document and export", "History"]


def test_analysis_flow_shows_counts_and_a_mapping_with_nothing_confirmed():
    at = run_analysis()
    assert not at.exception, [e.value for e in at.exception]
    ctx = at.session_state["etld_ctx"]
    assert ctx.mapping.counts()["INFERRED - DIRECT"] == 13 and len(ctx.structures) == 4
    metrics = {m.label: m.value for m in at.metric}
    assert metrics["Statement"] == "INSERT" and metrics["Target columns mapped"] == "18" and metrics["Uncertain mappings"] == "0"
    assert "Inferred - direct" in metrics and not any("confirmed" == str(m.value).lower() for m in at.metric)
    assert "etld_decisions" in at.session_state and at.session_state["etld_decisions"] == {}      # the app records no decisions itself


def test_handoff_tab_generates_a_prompt_and_export_tab_builds_the_documents():
    at = run_analysis()
    next(b for b in at.button if b.label == "Generate prompt").click().run()
    assert not at.exception, [e.value for e in at.exception]
    prompt = at.session_state["etld_prompt"]
    assert prompt.workflow_key == "ETL_DOCUMENTATION" and "SEVERITY_RANK" in prompt.text and "INFERRED by this application" in prompt.text
    assert any("Preview of the documentation" in e.label for e in at.expander)
    assert any(b.label == "Also save the three files under outputs/documentation/" for b in at.button)
    assert [d.proto.label if hasattr(d, "proto") else "" for d in at.get("download_button")] != []
