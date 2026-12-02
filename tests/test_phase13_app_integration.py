"""Phase 13: the REAL app.py driven headlessly (Streamlit AppTest) with no Snowflake configured and no .env read.
Every sidebar page must render without an exception and report an accurate status. No network, no credentials."""
import pytest
import streamlit as st
from streamlit.testing.v1 import AppTest

from config.settings import PROJECT_ROOT

PAGES = ["Home", "Snowflake Explorer", "Claude Handoff Center", "SQL Developer", "SQL Optimizer", "ETL Documentation", "Data Quality & RCA", "SQL Migration", "Log Analyzer",
         "Test Generator", "Agent Orchestrator", "Audit History", "Settings"]


@pytest.fixture()
def app(tmp_path, monkeypatch):
    for k in list(__import__("os").environ):
        if k.startswith("SNOWFLAKE_"):
            monkeypatch.delenv(k)
    monkeypatch.setenv("COPILOT_DISABLE_DOTENV", "1")
    monkeypatch.setenv("COPILOT_AUDIT_DIR", str(tmp_path / "audit"))
    monkeypatch.setenv("COPILOT_OUTPUTS_DIR", str(tmp_path / "out"))
    st.cache_resource.clear()
    at = AppTest.from_file(str(PROJECT_ROOT / "app.py"), default_timeout=60).run()
    yield at
    st.cache_resource.clear()


def texts(at):
    return " ".join(str(e.value) for coll in (at.markdown, at.info, at.warning, at.success, at.error, at.caption, at.title, at.header, at.subheader) for e in coll)


def test_the_app_starts_and_states_that_snowflake_is_not_configured(app):
    assert not app.exception, [e.value for e in app.exception]
    t = texts(app)
    assert "SNOWFLAKE:" in t and "CONNECTED" not in t.upper().replace("NOT CONNECTED", "") and "AI: " in t


@pytest.mark.parametrize("page", PAGES)
def test_every_sidebar_page_renders_without_an_error(app, page):
    app.sidebar.radio(key="nav").set_value(page).run()
    assert not app.exception, (page, [e.value for e in app.exception])
    assert len(app.markdown) > 0


def test_navigation_lists_every_module_of_the_brief(app):
    labels = list(app.sidebar.radio(key="nav").options)
    assert labels == PAGES


@pytest.mark.parametrize("page,needle", [("SQL Optimizer", "structurally simpler query is not necessarily faster"), ("ETL Documentation", "not confirmed mappings"),
                                         ("Data Quality & RCA", "never presented as confirmed"), ("SQL Migration", "DRAFT CONVERSION"), ("Log Analyzer", "executed or obeyed"),
                                         ("Test Generator", "NOT_RUN"), ("Agent Orchestrator", "never executes DDL/DML")])
def test_each_module_page_shows_its_honesty_notice(app, page, needle):
    app.sidebar.radio(key="nav").set_value(page).run()
    assert needle.lower() in texts(app).lower().replace("&amp;", "&"), page


def test_pages_without_snowflake_explain_what_is_missing_instead_of_failing(app):
    for page, needle in (("Data Quality & RCA", "not configured"), ("Snowflake Explorer", "not configured"), ("SQL Developer", "not configured")):
        app.sidebar.radio(key="nav").set_value(page).run()
        assert not app.exception and needle in texts(app).lower(), page


def test_log_analyzer_works_end_to_end_in_the_real_app(app):
    app.sidebar.radio(key="nav").set_value("Log Analyzer").run()
    app.text_area(key="log_paste_log").set_value("2026-12-01 10:00:00 ERROR 002003 (42S02): SQL compilation error: Object 'T' does not exist or not authorized.").run()
    next(b for b in app.button if b.label == "Analyze").click().run()
    assert not app.exception and "OBJECT_NOT_FOUND" in app.dataframe[0].value.to_string() and app.session_state["log_a"].errors == 1


def test_migration_page_converts_in_the_real_app(app):
    app.sidebar.radio(key="nav").set_value("SQL Migration").run()
    app.text_area(key="mig_sql").set_value("SELECT TOP 5 a FROM t ORDER BY a").run()
    app.selectbox(key="mig_d").set_value("SQL Server (T-SQL)").run()
    next(b for b in app.button if b.label == "Convert").click().run()
    assert not app.exception and "LIMIT 5" in app.session_state["mig_m"].converted_sql and len(app.metric) == 3


def test_orchestrator_page_starts_a_workflow_and_fails_clearly_without_snowflake(app):
    app.sidebar.radio(key="nav").set_value("Agent Orchestrator").run()
    app.text_area(key="wf_req").set_value("Add LOCAL_ACCOUNT_CODE to FACT_CUSTOMER_ALERT").run()
    app.text_input(key="wf_tt").set_value("COPILOT_SAMPLE_DB.ANALYTICS.FACT_CUSTOMER_ALERT").run()
    next(b for b in app.button if b.label == "Start").click().run()
    assert not app.exception
    assert "not configured" in texts(app).lower() and "FAILED" in str([m.value for m in app.metric])


def test_test_generator_page_generates_without_snowflake(app):
    app.sidebar.radio(key="nav").set_value("Test Generator").run()
    app.text_area(key="tg_crit").set_value("- Region must be populated").run()
    next(b for b in app.button if b.label == "Generate test cases").click().run()
    assert not app.exception and app.session_state["tg_gen"].cases and all(c.status == "NOT_RUN" for c in app.session_state["tg_cases"])


def test_shared_services_are_built_once_and_shared(app):
    from app import get_services
    a, b = get_services(), get_services()
    assert a is b
    s = a
    assert s["dq"].engine._sf is s["snowflake"] and s["sqldev"].snowflake is s["snowflake"] and s["etl"]._sd is s["sqldev"] and s["workflows"].svc is s
    assert s["handoff"] is s["sqlreview"]._hc and s["audit"] is s["dq"]._audit and s["settings"] is s["snowflake"]._settings


def test_audit_page_lists_operations_after_use(app):
    app.sidebar.radio(key="nav").set_value("Log Analyzer").run()
    app.text_area(key="log_paste_log").set_value("2026-12-01 10:00:00 ERROR boom").run()
    next(b for b in app.button if b.label == "Analyze").click().run()
    app.sidebar.radio(key="nav").set_value("Audit History").run()
    assert not app.exception and "log_analysis" in app.dataframe[0].value.to_string()
