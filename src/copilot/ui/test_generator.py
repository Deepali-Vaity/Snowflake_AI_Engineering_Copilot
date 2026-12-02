"""Test Case Generator workspace. Cases start NOT_RUN with no actual results; only a person records outcomes."""
from __future__ import annotations

import dataclasses
import html

import pandas as pd
import streamlit as st

from copilot.services.response_validator import LABEL
from copilot.services.testgen_engine import FIELDS, HEAD, PRIORITIES, STATUSES, TestCase, merge, to_csv, to_xlsx
from copilot.ui.handoff_center import INSTRUCTIONS, copy_button

SK = "tg_"


def render(svc: dict) -> None:
    s, cfg = svc["testgen"], svc["settings"].snowflake
    st.markdown('<div class="hero"><h1>Test Case Generator</h1><p>Deterministic test cases from the user story, acceptance criteria, metadata, transformation SQL and DQ '
                'rules, plus a manual Claude handoff for more. Nothing is executed and no result is invented.</p></div>', unsafe_allow_html=True)
    st.markdown('<div class="banner"><b>AI MODE: MANUAL HANDOFF.</b> Every case starts <b>NOT_RUN</b> with an empty actual result.</div>', unsafe_allow_html=True)
    story = st.text_area("User story", height=70, key=SK + "story")
    crit = st.text_area("Acceptance criteria (one per line)", height=90, key=SK + "crit")
    req = st.text_area("Business requirements", height=60, key=SK + "req")
    c1, c2 = st.columns(2)
    tgt = c1.text_input("Target table (DATABASE.SCHEMA.TABLE)", key=SK + "tgt")
    srcs = c2.text_input("Source tables (comma separated)", key=SK + "src")
    sql = st.text_area("Transformation SQL (optional)", height=140, key=SK + "sql")
    rules = st.session_state.get("dq_rules", [])
    st.caption(f"{len(rules)} DQ rule(s) from the Data Quality module will be used." if rules else "No DQ rules configured (Data Quality module).")
    structs = []
    if svc["snowflake"].is_configured and (tgt.strip() or srcs.strip()):
        refs = [tuple(x.strip().split(".")) for x in ([tgt] + srcs.split(",")) if x.strip() and len(x.strip().split(".")) == 3]
        if st.button("Read table metadata from Snowflake") and refs:
            ok, bad = svc["dq"].structures(refs)
            st.session_state[SK + "structs"] = ok
            for n, cat, msg in bad:
                st.error(f"{n}: {cat}: {msg}")
        structs = st.session_state.get(SK + "structs", [])
    elif not svc["snowflake"].is_configured:
        st.warning("Snowflake is not configured: tests are generated without metadata.")
    if st.button("Generate test cases", type="primary"):
        st.session_state[SK + "gen"] = s.generate(story=story, criteria=crit, requirement=req, structures=structs, target=tgt.strip(), sql=sql, rules=rules)
        st.session_state[SK + "cases"] = list(st.session_state[SK + "gen"].cases)
    gen = st.session_state.get(SK + "gen")
    if gen is None:
        return
    cases = st.session_state[SK + "cases"]
    if gen.missing_rules:
        with st.expander(f"Missing business rules / information ({len(gen.missing_rules)})", expanded=True):
            for m in gen.missing_rules:
                st.markdown(f"- {html.escape(m)}", unsafe_allow_html=True)
    st.markdown("#### Handoff (manual)")
    if st.button("Generate Claude prompt for more cases"):
        try:
            st.session_state[SK + "prompt"] = s.create_prompt(story, crit, req, structs, tgt.strip(), sql, rules, gen)
        except Exception as exc:  # noqa: BLE001
            st.error(getattr(exc, "message", str(exc)))
    p = st.session_state.get(SK + "prompt")
    if p is not None:
        st.code(p.text, language="markdown")
        copy_button(p.text)
        with st.expander("How to use Claude Enterprise"):
            st.markdown(INSTRUCTIONS)
        t = st.text_area("Paste Claude's test cases", key=SK + "in", height=180)
        o = st.checkbox("I confirm this text was produced by Claude Enterprise for this prompt", key=SK + "o")
        if st.button("Parse and add the cases"):
            base, pr = s.parse_reply(p, t, o)
            st.markdown(f'<div class="banner"><b>{html.escape(LABEL)}</b></div>', unsafe_allow_html=True)
            for i in pr.issues:
                st.warning(i)
            if pr.cases:
                st.session_state[SK + "cases"] = merge(cases, pr.cases)
                cases = st.session_state[SK + "cases"]
                st.success(f"{len(pr.cases)} case(s) added (reply validation: {base.status}). All are NOT_RUN.")
    st.markdown(f"#### Test cases ({len(cases)})")
    st.caption("Set Status and Actual result yourself after running a test. The application never does.")
    df = pd.DataFrame([dataclasses.asdict(c) for c in cases])[list(FIELDS)]
    edited = st.data_editor(df, hide_index=True, width="stretch", key=SK + "ed", disabled=[f for f in FIELDS if f not in ("status", "actual_result", "priority")],
                            column_config={"status": st.column_config.SelectboxColumn(options=list(STATUSES), required=True),
                                           "priority": st.column_config.SelectboxColumn(options=list(PRIORITIES), required=True)})
    updated = [dataclasses.replace(c, status=r["status"], actual_result=str(r["actual_result"] or ""), priority=r["priority"]) for c, (_, r) in zip(cases, edited.iterrows())]
    st.session_state[SK + "cases"] = updated
    sel = st.selectbox("Show validation SQL for", [""] + [c.test_id for c in updated], key=SK + "sel")
    for c in updated:
        if c.test_id == sel:
            st.code(c.validation_sql or "-- no validation SQL could be derived for this case", language="sql")
            st.caption("Run it in the SQL Developer module (it validates and asks for approval) or in Snowflake.")
    a, b = st.columns(2)
    a.download_button("Download CSV", to_csv(updated), file_name="test_cases.csv", mime="text/csv", type="primary")
    b.download_button("Download Excel", to_xlsx(updated, gen.missing_rules), file_name="test_cases.xlsx", mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
