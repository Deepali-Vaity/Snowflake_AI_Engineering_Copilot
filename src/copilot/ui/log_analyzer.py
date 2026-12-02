"""Snowflake Log Analyzer workspace. Logs are untrusted: redacted, never executed, never obeyed."""
from __future__ import annotations

import html
from pathlib import Path

import pandas as pd
import streamlit as st

from copilot.services.file_service import FileServiceError
from copilot.services.log_analyzer import ALLOWED_LOG_EXTENSIONS, MAX_LINES, build_csv, build_markdown, repeated
from copilot.services.response_validator import LABEL
from copilot.ui.handoff_center import INSTRUCTIONS, copy_button
from copilot.utils.helpers import utc_now_iso

SK = "log_"


def render(svc: dict) -> None:
    s, files = svc["loganalyzer"], svc["files"]
    st.markdown('<div class="hero"><h1>Snowflake Log Analyzer</h1><p>Parse TXT, LOG and CSV files, classify errors with fixed rules, group repeated errors, '
                'build a timeline and export an RCA report. Nothing in a log is executed or obeyed.</p></div>', unsafe_allow_html=True)
    st.markdown('<div class="banner"><b>AI MODE: MANUAL HANDOFF.</b> No API call. Credentials, tokens and e-mail addresses are redacted when detected '
                '(best effort). Categories appear only when a rule matched the text shown.</div>', unsafe_allow_html=True)
    up = st.file_uploader("Log file (.txt, .log, .csv)", type=[e.lstrip(".") for e in ALLOWED_LOG_EXTENSIONS], key=SK + "up")
    pasted = st.text_area("...or paste log text", height=120, key=SK + "paste_log")
    text, name = "", "pasted.log"
    if up is not None:
        try:
            if Path(up.name).suffix.lower() not in ALLOWED_LOG_EXTENSIONS:
                raise FileServiceError(f"Only {', '.join(ALLOWED_LOG_EXTENSIONS)} files are accepted.")
            if b"\x00" in up.getvalue()[:4096]:
                raise FileServiceError("The file looks binary (it contains NUL bytes) and was rejected.")
            loaded = files.read_upload(up.name, up.getvalue())
            text, name = loaded.text, loaded.filename
            st.caption(f"Using {name} ({loaded.size_bytes:,} bytes). Analysis is capped at {MAX_LINES:,} lines.")
        except FileServiceError as exc:
            st.error(str(exc))
    elif pasted.strip():
        text = pasted
    if st.button("Analyze", type="primary", disabled=not text.strip()):
        st.session_state[SK + "a"] = s.analyze(text, name)
        st.session_state.pop(SK + "prompt", None)
        st.session_state.pop(SK + "reply", None)
    a = st.session_state.get(SK + "a")
    if a is None:
        st.info("Upload or paste a log and press Analyze.")
        return
    c = st.columns(5)
    c[0].metric("Lines", f"{a.total_lines:,}")
    c[1].metric("Errors", f"{a.errors:,}")
    c[2].metric("Warnings", f"{a.warnings:,}")
    c[3].metric("Distinct patterns", len(a.groups))
    c[4].metric("Repeated (2+)", len(repeated(a)))
    for n in a.notes:
        st.warning(n)
    if a.suspicious:
        st.error(f"{len(a.suspicious)} line(s) contain instruction-like text (shown as data only; never followed or executed): lines "
                 + ", ".join(str(l) for l, _ in a.suspicious[:10]))
    if a.category_counts:
        st.bar_chart(pd.Series(a.category_counts, name="errors"))
    st.markdown("##### Error groups (ordered by severity, then count)")
    st.dataframe(pd.DataFrame([{"Severity": g.severity, "Category": g.category, "Count": g.count, "First": g.first, "Last": g.last, "Codes": ", ".join(g.codes),
                                "Evidence": g.confidence, "Pattern": g.signature} for g in a.groups]), width="stretch", hide_index=True)
    if a.timeline:
        st.markdown(f"##### Timeline (errors per {a.bucket})")
        st.dataframe(pd.DataFrame([{"Bucket": b, **cnt} for b, cnt in a.timeline]).fillna(0), width="stretch", hide_index=True)
        st.caption("The first error in a log is not necessarily the root cause.")
    for g in a.groups[:10]:
        with st.expander(f"{g.severity} | {g.category} | x{g.count}"):
            st.code(g.example, language="text")
            st.markdown("**Rule evidence:** " + (html.escape("; ".join(f"{r}: {t}" for r, t in g.evidence)) or "none"), unsafe_allow_html=True)
            st.markdown("**Possible causes (hypotheses):**\n" + "\n".join(f"- {h}" for h in g.hypotheses))
            st.markdown("**Investigation:**\n" + "\n".join(f"- {h}" for h in g.investigation))
            st.markdown("**Corrective recommendations (proposals):**\n" + "\n".join(f"- {h}" for h in g.actions))
    st.markdown("#### Claude handoff (manual)")
    q = st.text_input("Extra question (optional)", key=SK + "q")
    if st.button("Generate prompt (redacted, bounded excerpt)"):
        try:
            st.session_state[SK + "prompt"] = s.create_prompt(a, q)
        except Exception as exc:  # noqa: BLE001
            st.error(getattr(exc, "message", str(exc)))
    p = st.session_state.get(SK + "prompt")
    reply_text = None
    if p is not None:
        st.code(p.text, language="markdown")
        copy_button(p.text)
        with st.expander("How to use Claude Enterprise"):
            st.markdown(INSTRUCTIONS)
        t = st.text_area("Paste Claude's reply", key=SK + "reply_in", height=160)
        o = st.checkbox("I confirm this text was produced by Claude Enterprise for this prompt", key=SK + "origin")
        if st.button("Validate reply"):
            st.session_state[SK + "reply"] = (s.check_reply(p, t, o), t)
        r = st.session_state.get(SK + "reply")
        if r:
            st.markdown(f'<div class="banner"><b>{html.escape(LABEL)}</b></div>', unsafe_allow_html=True)
            (st.success if r[0].status == "VALID" else st.warning)(f"Validation: {r[0].status}")
            reply_text = r[1] if r[0].status not in ("MISSING", "INVALID") else None
    md = build_markdown(a, utc_now_iso(), reply_text)
    d1, d2 = st.columns(2)
    d1.download_button("Markdown RCA report", md, file_name="log_rca_report.md", mime="text/markdown", type="primary")
    d2.download_button("CSV summary", build_csv(a), file_name="log_error_summary.csv", mime="text/csv")
