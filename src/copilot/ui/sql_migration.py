"""SQL Migration workspace (legacy dialect -> Snowflake). Draft conversion + manual Claude handoff. Nothing is executed."""
from __future__ import annotations

import html

import pandas as pd
import streamlit as st

from copilot.services.migration_engine import DIALECTS, DRAFT_NOTICE, TARGET, build_report, compare_versions, validate_converted
from copilot.services.response_validator import LABEL
from copilot.ui.handoff_center import INSTRUCTIONS, copy_button
from copilot.utils.helpers import utc_now_iso

SK = "mig_"


def render(svc: dict) -> None:
    s = svc["migration"]
    st.markdown('<div class="hero"><h1>SQL Migration and Modernization</h1><p>Convert Oracle, T-SQL, MySQL or PostgreSQL to Snowflake SQL with SQLGlot, see '
                'manual-review warnings, and use a manual Claude handoff for the rest.</p></div>', unsafe_allow_html=True)
    st.markdown('<div class="banner"><b>AI MODE: MANUAL HANDOFF.</b> ' + html.escape(DRAFT_NOTICE) + " DDL and DML are never executed.</div>", unsafe_allow_html=True)
    c1, c2 = st.columns([1, 3])
    label = c1.selectbox("Source dialect", list(DIALECTS), key=SK + "d")
    sql = c2.text_area("Legacy SQL", height=200, key=SK + "sql")
    req = st.text_input("Requirement / notes (optional)", key=SK + "req")
    if st.button("Convert", type="primary", disabled=not sql.strip()):
        st.session_state[SK + "m"] = s.convert(sql, label)
        for k in ("prompt", "reply"):
            st.session_state.pop(SK + k, None)
    m = st.session_state.get(SK + "m")
    if m is None:
        return
    st.markdown("#### Side by side")
    a, b = st.columns(2)
    a.markdown(f"**Original ({m.dialect_label})**")
    a.code(m.source_sql, language="sql")
    b.markdown(f"**SQLGlot draft ({TARGET}, unverified)**")
    b.code(m.converted_sql or "-- nothing could be converted automatically", language="sql")
    c = st.columns(3)
    c[0].metric("Statements", len(m.conversions))
    c[1].metric("Manual-review warnings", len(m.manual))
    c[2].metric("Unsupported expressions", len(m.unsupported))
    if m.warnings:
        st.dataframe(pd.DataFrame([{"Severity": w.severity.upper(), "Category": w.category, "Warning": w.message} for w in m.warnings]), width="stretch", hide_index=True)
    if m.function_map:
        with st.expander(f"Converted expressions ({len(m.function_map)})"):
            st.dataframe(pd.DataFrame(m.function_map, columns=["Source", "Snowflake"]), width="stretch", hide_index=True)
    v0 = validate_converted(m.converted_sql) if m.converted_sql else None
    if v0 and v0.statements:
        st.caption(("Draft parses as Snowflake SQL (syntax only). " if v0.syntax_ok else "Draft has syntax problems. ") + v0.note)
    st.markdown("#### Claude handoff (manual)")
    if st.button("Generate migration prompt"):
        try:
            st.session_state[SK + "prompt"] = s.create_prompt(m, req)
        except Exception as exc:  # noqa: BLE001
            st.error(getattr(exc, "message", str(exc)))
    p = st.session_state.get(SK + "prompt")
    manual, comparison, validation, origin_label = "", None, None, ""
    if p is not None:
        st.code(p.text, language="markdown")
        copy_button(p.text)
        with st.expander("How to use Claude Enterprise"):
            st.markdown(INSTRUCTIONS)
        t = st.text_area("Paste Claude's reply", key=SK + "in", height=180)
        o = st.checkbox("I confirm this text was produced by Claude Enterprise for this prompt", key=SK + "o")
        if st.button("Validate reply"):
            st.session_state[SK + "reply"] = (s.check_reply(p, t, o), o)
        r = st.session_state.get(SK + "reply")
        if r:
            res, o_ok = r
            st.markdown(f'<div class="banner"><b>{html.escape(LABEL)}</b></div>', unsafe_allow_html=True)
            (st.success if res["base"].status == "VALID" else st.warning)(f"Reply validation: {res['base'].status}")
            for i in res["issues"]:
                st.warning(i)
            if res["sql"]:
                manual, validation, origin_label = res["sql"], res["validation"], f"{LABEL}; origin {'confirmed' if o_ok else 'NOT confirmed'}"
                st.markdown("**Converted SQL from the reply (unverified)**")
                st.code(manual, language="sql")
                st.dataframe(pd.DataFrame(validation.statements, columns=["#", "Parses (SQLGlot)", "Type", "Executable here", "Note"]), width="stretch", hide_index=True)
                if validation.leftovers:
                    st.warning("Legacy constructs still present: " + ", ".join(validation.leftovers))
                comparison = compare_versions(m.converted_sql, manual)
                if comparison["comparable"]:
                    st.caption("Draft vs reply (heuristic): " + comparison["summary"])
                    for ch in comparison["changes"][:15]:
                        st.markdown(f"- {html.escape(ch)}", unsafe_allow_html=True)
    rep = build_report(m, manual, validation or v0, comparison, (), utc_now_iso(), origin_label)
    st.download_button("Download migration report (.md)", rep, file_name="sql_migration_report.md", mime="text/markdown", type="primary")
    with st.expander("Preview report"):
        st.markdown(rep)
