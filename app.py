"""Snowflake AI Engineering Copilot: Streamlit frontend (Phase 1 foundation).

AI mode is MANUAL HANDOFF: this app builds prompts and accepts pasted replies.
It does not call any AI service.
"""
from __future__ import annotations

import html
import sys
from dataclasses import asdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent
for _p in (ROOT, ROOT / "src"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import pandas as pd  # noqa: E402
import streamlit as st  # noqa: E402

from config.settings import (  # noqa: E402
    AI_MODE, AI_MODE_DESCRIPTION, APP_NAME, APP_VERSION, conflict_help, env_conflicts, load_settings,
)
from copilot.modules.orchestrator import Orchestrator  # noqa: E402
from copilot.services.audit_service import (  # noqa: E402
    STATUS_FAILURE, STATUS_REJECTED, STATUS_SUCCESS, AuditService,
)
from copilot.services.artifact_service import ArtifactService  # noqa: E402
from copilot.services.file_service import FileService  # noqa: E402
from copilot.services.handoff_service import HandoffCenterService  # noqa: E402
from copilot.services.handoff_templates import MODULE_WORKFLOWS, TEMPLATES  # noqa: E402
from copilot.services.prompt_builder import PromptBuilder  # noqa: E402
from copilot.services.response_validator import ResponseValidator  # noqa: E402
from copilot.services.metadata_service import MetadataService, Snapshot  # noqa: E402
from copilot.services.prompt_service import PromptService  # noqa: E402
from copilot.services.snowflake_artifact_store import SnowflakeArtifactStore  # noqa: E402
from copilot.services.snowflake_service import (  # noqa: E402
    ConnectionStatus, SnowflakeService, privileged_role_warning,
)
from copilot.services.sql_validator import SqlValidator  # noqa: E402
from copilot.services.sql_developer_service import SqlDeveloperService  # noqa: E402
from copilot.services.sql_review_service import SqlReviewService  # noqa: E402
from copilot.services.query_history_service import QueryHistoryService  # noqa: E402
from copilot.services.sql_optimizer_service import SqlOptimizerService  # noqa: E402
from copilot.services.etl_documentation_service import EtlDocumentationService  # noqa: E402
from copilot.bootstrap import build_services  # noqa: E402
from copilot.ui import (  # noqa: E402
    data_quality, etl_documentation, handoff_center, log_analyzer, orchestrator, sql_developer, sql_migration, sql_optimizer, sql_review, test_generator,
)
from copilot.utils.helpers import format_duration_ms  # noqa: E402

NAV = [
    ("Home", None),
    ("Snowflake Explorer", None),
    ("Claude Handoff Center", None),
    ("SQL Developer", "sql_developer"),
    ("SQL Optimizer", "sql_optimizer"),
    ("ETL Documentation", "etl_documentation"),
    ("Data Quality & RCA", "data_quality"),
    ("SQL Migration", "migration"),
    ("Log Analyzer", "log_analyzer"),
    ("Test Generator", "test_generator"),
    ("Agent Orchestrator", "orchestrator"),
    ("Audit History", None),
    ("Settings", None),
]

CSS = """
<style>
:root { --navy:#0a1a33; --panel:#102a4c; --panel2:#163763; --line:#24508a;
        --accent:#3b9eff; --ok:#2ecc8f; --warn:#f5b942; --bad:#ff6b6b; --muted:#9fb6d9; }
.stApp { background: linear-gradient(180deg,#0a1a33 0%,#07142a 100%); }
section[data-testid="stSidebar"] { background:#071428; border-right:1px solid var(--line); }
h1,h2,h3 { color:#eaf2ff; letter-spacing:.2px; }
.hero { background:linear-gradient(90deg,#123a6e,#0d2748); border:1px solid var(--line);
        border-radius:12px; padding:20px 24px; margin-bottom:18px; }
.hero h1 { margin:0; font-size:1.7rem; }
.hero p { margin:.35rem 0 0 0; color:var(--muted); }
.card { background:var(--panel); border:1px solid var(--line); border-radius:10px;
        padding:14px 16px; height:100%; }
.card .label { color:var(--muted); font-size:.75rem; text-transform:uppercase; letter-spacing:.8px; }
.card .value { font-size:1.25rem; font-weight:650; margin-top:4px; }
.card .sub { color:var(--muted); font-size:.8rem; margin-top:4px; }
.pill { display:inline-block; padding:2px 10px; border-radius:999px; font-size:.72rem;
        font-weight:700; letter-spacing:.6px; border:1px solid currentColor; }
.pill.ok{color:var(--ok);} .pill.warn{color:var(--warn);} .pill.bad{color:var(--bad);}
.pill.info{color:var(--accent);}
.banner { background:#0f2f5a; border-left:4px solid var(--warn); padding:10px 14px;
          border-radius:6px; color:#dbe8ff; margin:8px 0 16px 0; }
</style>
"""


# ----------------------------------------------------------------- services
@st.cache_resource
def get_services() -> dict:
    """All shared services come from one factory (copilot/bootstrap.py), the same one the tests use."""
    return build_services(load_settings())


def esc(value) -> str:
    return html.escape(str(value))


def card(label: str, value: str, sub: str = "", pill: str = "") -> str:
    pill_html = f'<span class="pill {pill}">{esc(value)}</span>' if pill else esc(value)
    return (f'<div class="card"><div class="label">{esc(label)}</div>'
            f'<div class="value">{pill_html}</div><div class="sub">{esc(sub)}</div></div>')


def ai_banner() -> None:
    st.markdown(f'<div class="banner"><b>AI MODE: {esc(AI_MODE)}.</b> {esc(AI_MODE_DESCRIPTION)}</div>',
                unsafe_allow_html=True)


def snowflake_state(svc: dict) -> tuple:
    """(label, pill_class, sub) reflecting what is actually known."""
    if not svc["snowflake"].is_configured:
        missing = ", ".join(svc["settings"].snowflake.missing_fields())
        return "NOT CONFIGURED", "warn", f"Missing: {missing}"
    status = st.session_state.get("sf_status")
    if status is None:
        return "NOT TESTED", "info", "Configured. Use 'Test connection' to verify."
    if status.ok:
        return "CONNECTED", "ok", f"Tested in {format_duration_ms(status.duration_ms)}"
    return "FAILED", "bad", f"{status.error_category}"


def run_connection_test(svc: dict) -> None:
    result = svc["snowflake"].test_connection()
    st.session_state["sf_status"] = result
    svc["audit"].record("settings", "connection_test",
                        STATUS_SUCCESS if result.ok else STATUS_FAILURE,
                        result.duration_ms, result.error_category)


def audit_dataframe(records) -> pd.DataFrame:
    cols = ["timestamp", "module", "operation_type", "status", "duration_ms",
            "error_category", "operation_id"]
    if not records:
        return pd.DataFrame(columns=cols)
    return pd.DataFrame([asdict(r) for r in records])[cols]


# ----------------------------------------------------------------- explorer
PERMISSION_WORKAROUND = (
    "Snowflake reported insufficient privileges for this operation. No elevated access is required "
    "or requested. Options: (1) point the Explorer at a database/schema your role can already use; "
    "(2) ask the object owner for USAGE on the database and schema and SELECT on the tables; "
    "(3) run the setup scripts in a database where your role has CREATE SCHEMA. Details and an "
    "example grant for an administrator are in docs/SNOWFLAKE_DATA_FOUNDATION.md."
)


NOT_FOUND_HELP = (
    "Snowflake reports the object as missing or not visible; it uses one message for both cases. If you "
    "expect the synthetic sample dataset here, it has probably not been created in this database yet: run "
    "`python scripts/setup_snowflake.py --execute` (dry run first without the flag). If the database already "
    "holds unrelated tables with the same names, use a separate one, e.g. `--database COPILOT_SAMPLE_DB`."
)


def load_explorer(svc: dict, database: str) -> None:
    """Query Snowflake (read-only) and keep the real result in session state."""
    snap = svc["metadata"].snapshot(database)
    st.session_state["explorer_snapshot"] = snap
    st.session_state.pop("explorer_counts", None)
    conn_errors = [e for e in snap.errors
                   if e[1] in ("connection", "authentication", "configuration", "timeout")]
    if snap.context:
        st.session_state["sf_status"] = ConnectionStatus(
            True, "Connected.", "none", snap.duration_ms,
            {k: v for k, v in snap.context.items() if k != "account"})
    elif conn_errors:
        st.session_state["sf_status"] = ConnectionStatus(
            False, conn_errors[0][2], conn_errors[0][1], snap.duration_ms)
    first = snap.errors[0][1] if snap.errors else "none"
    svc["audit"].record("explorer", "metadata_load", STATUS_FAILURE if snap.errors else STATUS_SUCCESS,
                        snap.duration_ms, first)


def page_explorer(svc: dict) -> None:
    st.markdown('<div class="hero"><h1>Snowflake Explorer</h1>'
                '<p>Read-only view of real Snowflake metadata from INFORMATION_SCHEMA. Nothing is '
                'simulated, and anything inferred is labelled.</p></div>', unsafe_allow_html=True)
    sf, cfg = svc["snowflake"], svc["settings"].snowflake
    snap: Snapshot | None = st.session_state.get("explorer_snapshot")
    label, pill, sub = snowflake_state(svc)
    ctx = snap.context if snap else {}

    c = st.columns(4)
    c[0].markdown(card("Configuration", "CONFIGURED" if sf.is_configured else "NOT CONFIGURED",
                       "Credentials are never displayed", "ok" if sf.is_configured else "warn"),
                  unsafe_allow_html=True)
    c[1].markdown(card("Connection", label, sub, pill), unsafe_allow_html=True)
    c[2].markdown(card("Current database", ctx.get("database", "Not loaded"),
                       f"Role: {ctx.get('role', '-')}  Warehouse: {ctx.get('warehouse', '-')}"),
                  unsafe_allow_html=True)
    c[3].markdown(card("Current schema", ctx.get("schema", "Not loaded"),
                       f"Snowflake {ctx.get('version', '-')}" if ctx else "Press Load metadata"),
                  unsafe_allow_html=True)

    if not sf.is_configured:
        st.warning("Snowflake is not configured. Missing: " + ", ".join(cfg.missing_fields()) +
                   ". Copy .env.example to .env and fill it in; no metadata can be shown until then.")
        return

    default_db = (snap.database if snap else "") or cfg.database or ctx.get("database", "")
    left, mid, right = st.columns([3, 1, 1])
    if snap and snap.databases:
        opts = list(snap.databases)
        idx = opts.index(default_db) if default_db in opts else 0
        database = left.selectbox("Database to inspect (visible to your role)", opts, index=idx)
    else:
        database = left.text_input("Database to inspect", value=default_db)
    if mid.button("Test connection", width="stretch"):
        with st.spinner("Connecting..."):
            run_connection_test(svc)
        st.rerun()
    if right.button("Load metadata", type="primary", width="stretch", disabled=not database.strip()):
        with st.spinner("Reading INFORMATION_SCHEMA..."):
            load_explorer(svc, database.strip())
        st.rerun()

    status = st.session_state.get("sf_status")
    if status is not None and not status.ok:
        st.error(f"Connection failed ({status.error_category}): {status.message}")
        if status.error_category == "permission":
            st.info(PERMISSION_WORKAROUND)
    if snap is None:
        st.info("No metadata loaded yet. Press Load metadata to query Snowflake.")
        return

    st.caption(f"Retrieved {snap.retrieved_at} UTC from database {snap.database}: {snap.queries_run} "
               f"queries in {format_duration_ms(snap.duration_ms)}.")
    for section, category, message in snap.errors:
        st.error(f"**{section}** ({category}): {message}")
    if any(cat == "permission" for _, cat, _ in snap.errors):
        with st.expander("How to work around this permission issue", expanded=True):
            st.write(PERMISSION_WORKAROUND)
    if any(cat == "not_found" for _, cat, _ in snap.errors):
        st.info(NOT_FOUND_HELP)
    role_warning = privileged_role_warning(ctx.get("role"))
    if role_warning:
        st.warning(role_warning)
    for note in snap.notes:
        st.caption(f"Note: {note}")

    t_tables, t_cols, t_lineage, t_defects = st.tabs(
        ["Tables and row counts", "Column metadata", "Source-to-target", "Defect register"])

    with t_tables:
        if not snap.tables:
            st.info("Snowflake returned no tables or views for this database "
                    "(they may not exist, or your role may not be able to see them).")
        else:
            counts = st.session_state.get("explorer_counts", {})
            rows = []
            for t in snap.tables:
                rc = counts.get((t.schema, t.name))
                exact = "" if rc is None else (rc.value if rc.value is not None
                                               else f"n/a ({rc.error_category})")
                rows.append({"Schema": t.schema, "Name": t.name, "Type": t.table_type,
                             "Rows (metadata)": t.row_count, "Rows (exact COUNT)": exact,
                             "Bytes": t.bytes, "Last altered": t.last_altered, "Comment": t.comment})
            st.dataframe(pd.DataFrame(rows), width="stretch", hide_index=True)
            st.caption("Rows (metadata) is Snowflake's table metadata: empty for views, can lag. "
                       "Exact runs COUNT(*) and needs SELECT privilege.")
            if st.button("Run exact row counts"):
                with st.spinner("Counting..."):
                    results = svc["metadata"].exact_row_counts(snap.database, snap.tables)
                st.session_state["explorer_counts"] = {(r.schema, r.table): r for r in results}
                bad = [r for r in results if r.value is None]
                svc["audit"].record("explorer", "row_count", STATUS_FAILURE if bad else STATUS_SUCCESS, 0,
                                    bad[0].error_category if bad else "none")
                st.rerun()
            for rc in counts.values():
                if rc.value is None:
                    st.error(f"COUNT on {rc.schema}.{rc.table} failed ({rc.error_category}): "
                             f"{rc.error_message}")

    with t_cols:
        if not snap.columns:
            st.info("No column metadata returned.")
        else:
            names = [f"{t.schema}.{t.name}" for t in snap.tables]
            pick = st.selectbox("Table or view", names)
            sch, tbl = pick.split(".", 1)
            cols = snap.columns_of(sch, tbl)
            st.dataframe(pd.DataFrame([{
                "#": c.position, "Column": c.name, "Data type": c.display_type,
                "Nullable": "YES" if c.nullable else "NO", "Default": c.default, "Comment": c.comment}
                for c in cols]), width="stretch", hide_index=True)
            st.caption(f"{len(cols)} columns in {pick}; {len(snap.columns)} column rows loaded in total.")

    with t_lineage:
        if not snap.lineage:
            st.info("No lineage evidence found. Discovery uses view definitions, the declared mapping "
                    "table (GOVERNANCE.SOURCE_TO_TARGET_MAP) and key-name matches; none were available.")
        else:
            st.dataframe(pd.DataFrame([{
                "Source": f"{e.source_table}.{e.source_column}",
                "Target": f"{e.target_table}.{e.target_column}",
                "Evidence": e.evidence, "Confidence": e.confidence, "Detail": e.detail}
                for e in snap.lineage]), width="stretch", hide_index=True)
            st.caption("view_definition: parsed from SQL stored in Snowflake. declared_mapping: documented "
                       "by the setup script, not verified against load code. name_match: weak guess "
                       "from column names.")

    with t_defects:
        if not snap.defects:
            st.info("No defect register found (GOVERNANCE.DQ_DEFECT_LOG missing, empty or not readable).")
        else:
            st.dataframe(pd.DataFrame(snap.defects), width="stretch", hide_index=True)
            st.caption("Synthetic, deliberately injected defects; counts were measured in the data.")


# -------------------------------------------------------------------- pages
def page_home(svc: dict) -> None:
    st.markdown(f'<div class="hero"><h1>{esc(APP_NAME)}</h1>'
                f'<p>Enterprise workbench for Snowflake engineering. Version {esc(APP_VERSION)}.</p></div>',
                unsafe_allow_html=True)
    ai_banner()

    label, pill, sub = snowflake_state(svc)
    modules = svc["orchestrator"].list_modules()
    c = st.columns(4)
    c[0].markdown(card("Application", "RUNNING", f"Phase 1 foundation, v{APP_VERSION}", "ok"),
                  unsafe_allow_html=True)
    c[1].markdown(card("Snowflake", label, sub, pill), unsafe_allow_html=True)
    c[2].markdown(card("AI operating mode", AI_MODE, "No direct AI connectivity", "info"),
                  unsafe_allow_html=True)
    c[3].markdown(card("Modules", f"{len(modules)} registered",
                       "All in planning/foundation stage in Phase 1"), unsafe_allow_html=True)

    if st.button("Test Snowflake connection", disabled=not svc["snowflake"].is_configured):
        with st.spinner("Connecting..."):
            run_connection_test(svc)
        st.rerun()
    status = st.session_state.get("sf_status")
    if status is not None and not status.ok:
        st.error(f"Connection failed ({status.error_category}): {status.message}")
    if status is not None and status.ok:
        st.caption("Session: " + ", ".join(f"{k}={v}" for k, v in status.details.items()))

    st.subheader("Available modules")
    st.dataframe(pd.DataFrame([{"Module": m.title, "Status": m.status,
                                "Uses Snowflake": "Yes" if m.uses_snowflake else "No",
                                "Description": m.description} for m in modules]),
                 width="stretch", hide_index=True)

    st.subheader("Recent activity")
    recent = svc["audit"].recent(10)
    if recent:
        st.dataframe(audit_dataframe(recent), width="stretch", hide_index=True)
    else:
        st.info("No activity recorded yet.")


def go_to_handoff_center(workflow_key: str) -> None:
    """Button callback: open the Claude Handoff Center with a workflow pre-selected."""
    st.session_state["nav"] = "Claude Handoff Center"
    st.session_state["hc_workflow"] = workflow_key


def render_handoff_pointer(module_key: str) -> None:
    workflow = MODULE_WORKFLOWS.get(module_key)
    if not workflow:
        return
    st.markdown("#### Claude handoff")
    st.caption(f"Use the Claude Handoff Center for this module's AI-assisted work "
               f"({TEMPLATES[workflow].title}). It builds the prompt, you take it to Claude Enterprise, "
               f"and the pasted reply is validated there. No AI is called.")
    st.button(f"Open Claude Handoff Center: {TEMPLATES[workflow].title}", key=f"goto_{module_key}",
              on_click=go_to_handoff_center, args=(workflow,))


def render_sql_checker(svc: dict, key: str) -> None:
    st.markdown("#### SQL validator (syntax and read-only check)")
    sql = st.text_area("SQL to check (not executed)", key=f"sqlchk_{key}", height=120)
    if st.button("Validate SQL", key=f"val_{key}"):
        result = svc["validator"].validate(sql)
        svc["audit"].record(key, "sql_validation",
                            STATUS_SUCCESS if result.is_executable else STATUS_REJECTED, 0,
                            "none" if result.is_executable else "validation")
        (st.success if result.is_executable else st.error)(result.message)
        st.caption(f"Syntax valid: {result.is_valid_syntax} | Statements: "
                   f"{result.statement_count} | Category: {result.category}")


def page_module(svc: dict, module_key: str) -> None:
    if module_key == "sql_developer":
        sql_developer.render(svc)
        return
    if module_key == "sql_optimizer":
        sql_optimizer.render(svc)
        return
    if module_key == "etl_documentation":
        etl_documentation.render(svc)
        return
    pages = {"data_quality": data_quality, "migration": sql_migration, "log_analyzer": log_analyzer, "test_generator": test_generator, "orchestrator": orchestrator}
    if module_key in pages:
        pages[module_key].render(svc)
        return
    info = svc["orchestrator"].get(module_key)
    st.markdown(f'<div class="hero"><h1>{esc(info.title)}</h1><p>{esc(info.description)}</p></div>',
                unsafe_allow_html=True)
    ai_banner()
    st.markdown(card("Implementation status", info.status.upper(),
                     "Module-specific workflow is not built yet.", "warn"), unsafe_allow_html=True)
    left, right = st.columns(2)
    left.markdown("**Available in Phase 1**")
    left.write(info.implemented_phase1)
    right.markdown("**Planned for later phases**")
    right.write(info.planned_later)
    st.divider()
    if module_key != "orchestrator":
        render_handoff_pointer(module_key)
        if info.uses_snowflake:
            st.divider()
            render_sql_checker(svc, module_key)
    else:
        st.dataframe(pd.DataFrame([{"Key": m.key, "Module": m.title, "Status": m.status}
                                   for m in svc["orchestrator"].list_modules()]),
                     width="stretch", hide_index=True)


def page_audit(svc: dict) -> None:
    st.markdown('<div class="hero"><h1>Audit History</h1>'
                '<p>Operation metadata only. No SQL text, inputs, passwords or tokens are stored.</p></div>',
                unsafe_allow_html=True)
    df = audit_dataframe(list(reversed(svc["audit"].read_all())))
    if df.empty:
        st.info("No audit records yet.")
        return
    f1, f2 = st.columns(2)
    mods = f1.multiselect("Module", sorted(df["module"].unique()))
    stats = f2.multiselect("Status", sorted(df["status"].unique()))
    if mods:
        df = df[df["module"].isin(mods)]
    if stats:
        df = df[df["status"].isin(stats)]
    st.caption(f"{len(df)} record(s)")
    st.dataframe(df, width="stretch", hide_index=True)


def page_settings(svc: dict) -> None:
    st.markdown('<div class="hero"><h1>Settings</h1>'
                '<p>Read-only view of the active configuration. Edit <code>.env</code> and restart '
                'the app to change values.</p></div>', unsafe_allow_html=True)
    ai_banner()
    rows = [{"Setting": k, "Value": str(v)} for k, v in svc["settings"].safe_dict().items()]
    st.dataframe(pd.DataFrame(rows), width="stretch", hide_index=True)
    st.caption("Passwords are never displayed.")
    if st.button("Test Snowflake connection", key="settings_test",
                 disabled=not svc["snowflake"].is_configured):
        with st.spinner("Connecting..."):
            run_connection_test(svc)
    status = st.session_state.get("sf_status")
    if status is not None:
        (st.success if status.ok else st.error)(status.message)
    if not svc["snowflake"].is_configured:
        st.warning("Snowflake is not configured. Copy .env.example to .env and fill it in.")


# --------------------------------------------------------------------- main
def main() -> None:
    st.set_page_config(page_title=APP_NAME, page_icon=":snowflake:", layout="wide")
    st.markdown(CSS, unsafe_allow_html=True)
    svc = get_services()

    with st.sidebar:
        st.markdown(f"### {esc(APP_NAME)}")
        st.markdown(f'<span class="pill info">AI: {esc(AI_MODE)}</span>', unsafe_allow_html=True)
        sf_label, sf_pill, _ = snowflake_state(svc)
        st.markdown(f'<span class="pill {sf_pill}">SNOWFLAKE: {esc(sf_label)}</span>', unsafe_allow_html=True)
        stale = env_conflicts()          # names only; the environment overrides .env
        if stale:
            st.warning(conflict_help(stale))
        choice = st.radio("Navigation", [n for n, _ in NAV], key="nav", label_visibility="collapsed")
        st.caption(f"v{APP_VERSION}")

    module_key = dict(NAV)[choice]
    if choice == "Home":
        page_home(svc)
    elif choice == "Snowflake Explorer":
        page_explorer(svc)
    elif choice == "Claude Handoff Center":
        handoff_center.render(svc)
    elif choice == "Audit History":
        page_audit(svc)
    elif choice == "Settings":
        page_settings(svc)
    else:
        page_module(svc, module_key)


main()
