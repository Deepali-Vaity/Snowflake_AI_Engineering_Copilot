"""Agent Orchestrator dashboard. Coordinates existing services; Claude steps are manual handoffs; nothing runs DDL/DML."""
from __future__ import annotations

import html

import pandas as pd
import streamlit as st

from copilot.services.workflow_engine import APPROVAL, CANCELLED, COMPLETED, DEFINITIONS, FAILED, HANDOFF, TERMINAL, TITLES, WAITING, WORKFLOWS, WorkflowError
from copilot.ui.handoff_center import copy_button

SK = "wf_"
ICON = {"COMPLETED": "✅", "SKIPPED": "⏭️", "WAITING_FOR_HUMAN": "🧑", "FAILED": "❌", "RUNNING": "⏳", "PENDING": "⬜", "CANCELLED": "🚫"}


def render(svc: dict) -> None:
    eng = svc["workflows"]
    st.markdown('<div class="hero"><h1>Agent Orchestrator</h1><p>Route a task to a workflow, track every step, stop at human checkpoints. No autonomous AI: Claude steps '
                'are manual handoffs and deterministic steps are plain Python.</p></div>', unsafe_allow_html=True)
    st.markdown('<div class="banner"><b>AI MODE: MANUAL HANDOFF.</b> The orchestrator never executes DDL/DML. An approval authorises a person to deploy outside this app.</div>', unsafe_allow_html=True)
    with st.expander("Start a workflow", expanded=not eng.workflows):
        req = st.text_area("Task / business requirement", key=SK + "req", height=80, placeholder="Add LOCAL_ACCOUNT_CODE to FACT_CUSTOMER_ALERT")
        cl = eng.classify(req) if req.strip() else None
        if cl:
            st.caption(f"Classifier (keyword rules, overridable): {cl.reason}")
        default = WORKFLOWS.index(cl.wtype) if cl and cl.wtype else 0
        wtype = st.selectbox("Workflow", WORKFLOWS, index=default, format_func=lambda w: TITLES[w], key=SK + "type")
        c1, c2 = st.columns(2)
        params = {"target_table": c1.text_input("Target table (DATABASE.SCHEMA.TABLE)", key=SK + "tt"),
                  "source_tables": [x.strip() for x in c2.text_input("Source tables (comma separated)", key=SK + "st").split(",") if x.strip()],
                  "new_column": c1.text_input("New column name (optional)", key=SK + "nc"), "dialect": c2.selectbox("Source dialect (migration)", ["Oracle", "SQL Server (T-SQL)", "MySQL", "PostgreSQL"], key=SK + "dl"),
                  "criteria": st.text_area("Acceptance criteria (optional)", key=SK + "ac", height=60),
                  "sql": st.text_area("SQL (optimization / ETL / migration)", key=SK + "sql", height=100), "log_text": st.text_area("Log text (log analysis)", key=SK + "log", height=80)}
        if st.button("Start", type="primary", disabled=not req.strip()):
            try:
                wf = eng.start(wtype, req, params)
                eng.advance(wf)
                st.session_state[SK + "cur"] = wf.wid
            except WorkflowError as exc:
                st.error(str(exc))
    dash = eng.dashboard()
    st.markdown("#### Workflows (this session)")
    st.dataframe(pd.DataFrame(dash) if dash else pd.DataFrame({"": ["none yet"]}), width="stretch", hide_index=True)
    cur = st.selectbox("Open workflow", [d["id"] for d in dash], key=SK + "pick", index=0 if dash else None) if dash else None
    if cur is None:
        _history(svc)
        return
    wf = eng.workflows[cur]
    c = st.columns(5)
    c[0].metric("State", wf.state)
    c[1].metric("Completed", sum(s.status in (COMPLETED, "SKIPPED") for s in wf.steps))
    c[2].metric("Pending", sum(s.status in ("PENDING", "RUNNING") for s in wf.steps))
    c[3].metric("Waiting for a person", sum(s.status == WAITING for s in wf.steps))
    c[4].metric("Failed", sum(s.status == FAILED for s in wf.steps))
    if wf.error:
        st.error(wf.error)
    st.dataframe(pd.DataFrame([{"": ICON.get(s.status, ""), "Step": s.step_id, "Name": s.name, "Tool": s.tool, "Kind": s.kind, "Status": s.status, "Input": s.input_summary,
                                "Output": s.output_ref, "Started": s.started_at, "Ended": s.ended_at, "Approval": s.approval_required, "Error": s.error} for s in wf.steps]),
                 width="stretch", hide_index=True)
    s = wf.current
    if s is not None and wf.state == WAITING:
        if s.kind == HANDOFF and wf.ctx.get("prompt") is not None:
            st.markdown(f"##### Human step: {s.name}")
            st.code(wf.ctx["prompt"].text, language="markdown")
            copy_button(wf.ctx["prompt"].text)
            t = st.text_area("Paste Claude's reply", key=f"{SK}in_{wf.wid}", height=160)
            o = st.checkbox("I confirm this text was produced by Claude Enterprise for this prompt", key=f"{SK}o_{wf.wid}")
            if st.button("Submit reply and continue", key=f"{SK}sub_{wf.wid}"):
                eng.submit_handoff(wf, s.step_id, t, o)
                st.rerun()
            if s.error:
                st.warning(s.error)
        elif s.kind == APPROVAL:
            st.markdown(f"##### Approval request: {s.name}")
            st.info(s.input_summary + ". Approving records your decision; it does NOT run anything.")
            for line in wf.ctx.get("summary_lines", []):
                st.markdown(f"- {html.escape(line)}", unsafe_allow_html=True)
            note = st.text_input("Decision note (who approves, on what basis) *", key=f"{SK}note_{wf.wid}")
            a, b = st.columns(2)
            if a.button("Approve", key=f"{SK}ap_{wf.wid}", disabled=not note.strip()):
                eng.decide(wf, s.step_id, True, note)
                st.rerun()
            if b.button("Reject (cancels the workflow)", key=f"{SK}rj_{wf.wid}", disabled=not note.strip()):
                eng.decide(wf, s.step_id, False, note)
                st.rerun()
    cols = st.columns(3)
    if wf.state == FAILED and cols[0].button("Retry the failed step", key=f"{SK}rt_{wf.wid}"):
        eng.retry(wf)
        st.rerun()
    if wf.state not in TERMINAL and cols[1].button("Cancel", key=f"{SK}cx_{wf.wid}"):
        eng.cancel(wf)
        st.rerun()
    rep = eng.report(wf)
    cols[2].download_button("Final report (.md)", rep, file_name=f"{wf.wid}_report.md", mime="text/markdown", key=f"{SK}dl_{wf.wid}")
    with st.expander("Final report preview"):
        st.markdown(rep)
    gen = wf.ctx.get("gen")
    if gen is not None:
        from copilot.services.testgen_engine import to_csv
        st.download_button("Generated test cases (CSV)", to_csv(gen.cases), file_name=f"{wf.wid}_test_cases.csv", mime="text/csv", key=f"{SK}tc_{wf.wid}")
    _history(svc)


def _history(svc) -> None:
    st.markdown("#### Execution history (stored metadata only)")
    store = svc["workflows"].store
    rows = []
    for wid in (store.list() if store else [])[:30]:
        try:
            w = store.load(wid)
            rows.append({"Workflow": w.title, "Id": w.wid, "State": w.state, "Created": w.created_at, "Steps": len(w.steps)})
        except (OSError, ValueError, KeyError):
            continue
    st.dataframe(pd.DataFrame(rows) if rows else pd.DataFrame({"": ["no stored workflows"]}), width="stretch", hide_index=True)
