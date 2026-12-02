"""SQL Review workspace (Streamlit). Manual Claude handoff; only approved single SELECTs ever run."""
from __future__ import annotations

import html

import pandas as pd
import streamlit as st

from copilot.services.artifact_service import ArtifactError
from copilot.services.file_service import ALLOWED_EXTENSIONS, FileServiceError
from copilot.services.handoff_templates import CONFIRM_TAG, REVIEW_LETTERS, REVIEW_SEVERITIES
from copilot.services.prompt_service import PromptError
from copilot.services.response_validator import LABEL, STATUS_INVALID, STATUS_MISSING, STATUS_VALID, STATUS_WARNINGS
from copilot.services.snowflake_service import SnowflakeServiceError
from copilot.services.sql_analysis import DISCLAIMER
from copilot.services.sql_developer_service import ExecutionRefused
from copilot.ui.handoff_center import INSTRUCTIONS, copy_button
from copilot.ui.sql_developer import _execute_select, _show_analysis, pill

SK = "sqlr_"
LETTER_TITLES = {"A": "Original SQL", "B": "Issues", "C": "Severity", "D": "Explanation", "E": "Corrected SQL",
                 "F": "Assumptions", "G": "Validation queries", "H": "Test cases"}
SEV_COLOR = {"Critical": "bad", "High": "bad", "Medium": "warn", "Low": "info", "Info": "info"}


def esc(v) -> str:
    return html.escape(str(v))


def _uploaded_text(files, up, current: str) -> str:
    if up is None:
        return current
    try:
        loaded = files.read_upload(up.name, up.getvalue())
        st.caption(f"Using uploaded file {loaded.filename} ({loaded.size_bytes:,} bytes).")
        return loaded.text
    except FileServiceError as exc:
        st.error(str(exc))
        return current


# ---------------------------------------------------------------------------- tab 1
def _tab_sql(svc) -> None:
    rev, files, cfg = svc["sqlreview"], svc["files"], svc["settings"].snowflake
    st.markdown("#### SQL to review")
    sql = st.text_area("SQL (one statement) *", key=f"{SK}sql", height=220,
                       placeholder="Paste the query, ETL statement or view definition to review.")
    sql = _uploaded_text(files, st.file_uploader("...or upload a SQL file", key=f"{SK}sql_file",
                                                 type=[e.lstrip(".") for e in ALLOWED_EXTENSIONS]), sql)
    st.text_area("What is this SQL supposed to do? (business intent)", key=f"{SK}intent", height=100,
                 placeholder="Without this the reviewer must guess; every guess becomes an assumption to confirm.")
    explain = st.checkbox("Also ask Snowflake to compile it (EXPLAIN; nothing is run)", key=f"{SK}explain_opt",
                          disabled=not svc["snowflake"].is_configured)
    if not svc["snowflake"].is_configured:
        st.warning("Snowflake is not configured: the review prompt will be built without table metadata.")
    if st.button("Analyze and load metadata", type="primary", disabled=not sql.strip()):
        with st.spinner("Reading the structure of every referenced table..."):
            ctx = rev.prepare(sql, cfg.database, cfg.schema, run_explain=explain) if svc["snowflake"].is_configured \
                else _offline_context(svc, sql)
        st.session_state[f"{SK}ctx"] = ctx
        st.session_state[f"{SK}tf"] = rev.tool_findings_text(ctx)
        for k in ("prompt", "report", "validated_text", "corrected", "cmp"):
            st.session_state.pop(SK + k, None)
    ctx = st.session_state.get(f"{SK}ctx")
    if ctx is None:
        st.info("Paste the SQL and press the button. The app reads the real structure of every table the SQL "
                "references and runs its static checks.")
        return
    c = st.columns(3)
    c[0].metric("Tables referenced", len(ctx.referenced))
    c[1].metric("Metadata loaded", len(ctx.load.extra))
    c[2].metric("Static findings", len([f for f in ctx.analysis.findings if f.check != "classification"]))
    for name, cat, msg in ctx.load.extra_errors:
        st.error(f"Could not load {name} ({cat}): {msg}")
    if ctx.analysis.statement_count > 1:
        st.warning("This input has several statements. A review compares one original with one corrected "
                   "statement, so review them one at a time.")
    if ctx.explain is not None:
        (st.success if ctx.explain.ok else st.error)(
            "Snowflake compiled the query successfully (nothing was run)." if ctx.explain.ok else
            f"Snowflake rejected the query ({ctx.explain.error_category}): {ctx.explain.message}")
    st.info(DISCLAIMER)
    _show_analysis(svc, ctx.load, 1, ctx.sql, ctx.analysis, prefix=SK)


def _offline_context(svc, sql):
    from copilot.services.sql_developer_service import StructureLoad
    from copilot.services.sql_review_service import ReviewContext
    from copilot.utils.helpers import utc_now_iso
    load = StructureLoad(loaded_at=utc_now_iso())
    return ReviewContext(sql, load, svc["sqldev"].analyze(sql, load), None, [], utc_now_iso())


# ---------------------------------------------------------------------------- tab 2
def _tab_prompt(svc) -> None:
    rev, files = svc["sqlreview"], svc["files"]
    ctx = st.session_state.get(f"{SK}ctx")
    if ctx is None:
        st.info("Analyze the SQL in step 1 first.")
        return
    st.markdown("#### What the reviewer will be given")
    st.text_area("Findings computed by this application (editable; labelled as not AI and not Snowflake validation)",
                 key=f"{SK}tf", height=170)
    evidence = st.text_area("Actual results you supply (optional): EXPLAIN output, query results, error messages",
                            key=f"{SK}evidence", height=110,
                            help="The reviewer may only describe results that appear here. Leave empty if you have none.")
    evidence = _uploaded_text(files, st.file_uploader("...or upload results as a text file", key=f"{SK}ev_file",
                                                      type=[e.lstrip(".") for e in ALLOWED_EXTENSIONS]), evidence)
    if st.button("Generate review prompt", type="primary", disabled=ctx.analysis.statement_count != 1):
        try:
            st.session_state[f"{SK}prompt"] = rev.create_prompt(
                ctx, st.session_state.get(f"{SK}intent", ""), evidence, st.session_state.get(f"{SK}tf", ""))
            for k in ("report", "validated_text", "corrected", "cmp"):
                st.session_state.pop(SK + k, None)
        except (PromptError, ArtifactError) as exc:
            st.error(str(exc))
    prompt = st.session_state.get(f"{SK}prompt")
    if prompt is None:
        return
    st.success(f"Prompt ready. Handoff id {prompt.handoff_id} | {len(prompt.text):,} characters | "
               f"actual results supplied: {'yes' if 'evidence' in prompt.supplied_inputs else 'no'}")
    for w in prompt.warnings:
        st.warning(w)
    st.code(prompt.text, language="markdown")
    a, b = st.columns(2)
    with a:
        copy_button(prompt.text)
    b.download_button("Download prompt (.md)", prompt.text, file_name=f"{prompt.handoff_id}_review_prompt.md",
                      mime="text/markdown", on_click=svc["sqldev"].record_download, args=("review_prompt",))
    with st.expander("How to use Claude Enterprise (manual handoff)", expanded=True):
        st.markdown(INSTRUCTIONS)


# ---------------------------------------------------------------------------- tab 3
def _checks_df(items) -> pd.DataFrame:
    order = {"error": 0, "warning": 1, "info": 2}
    return pd.DataFrame([{"Level": i.level.upper(), "Check": i.code, "Finding": i.message}
                         for i in sorted(items, key=lambda i: order[i.level])])


def _tab_review(svc) -> None:
    rev, hc = svc["sqlreview"], svc["handoff"]
    ctx, prompt = st.session_state.get(f"{SK}ctx"), st.session_state.get(f"{SK}prompt")
    if ctx is None or prompt is None:
        st.info("Generate the review prompt in step 2 first.")
        return
    text = st.text_area("Paste Claude's complete review reply", key=f"{SK}paste", height=260)
    origin = st.checkbox("I confirm this text was produced by Claude Enterprise in response to this prompt", key=f"{SK}origin")
    if st.button("Validate review", type="primary"):
        report = rev.review_response(prompt, ctx.sql, text, origin)
        st.session_state[f"{SK}report"] = report
        st.session_state[f"{SK}validated_text"] = text
        st.session_state[f"{SK}corrected"] = rev.analyze_corrected(ctx, report)
        st.session_state.pop(f"{SK}cmp", None)
    report = st.session_state.get(f"{SK}report")
    if report is None:
        return
    if text != st.session_state.get(f"{SK}validated_text"):
        st.warning("The text changed after validation. Press 'Validate review' again.")
    base = report.base
    st.markdown(f'<div class="banner"><b>{esc(LABEL)}</b><br>{esc(base.origin_text)}</div>', unsafe_allow_html=True)
    if report.status == STATUS_MISSING:
        st.error("No reply was pasted.")
        return
    {STATUS_VALID: st.success, STATUS_WARNINGS: st.warning, STATUS_INVALID: st.error}[report.status](
        f"Review validation: {report.status} | sections {len([l for l in REVIEW_LETTERS if l in report.sections])}/8 | "
        f"{len(report.errors)} error(s), {len(report.warnings)} warning(s)")

    # what a human must decide
    if report.needs_human_confirmation:
        with st.container(border=True):
            st.markdown("##### Human confirmation required")
            for c in report.confirmations:
                st.markdown(f"- {esc(c)}")
            if report.logic and report.logic.result_affecting:
                st.markdown("**The corrected SQL differs from the original in ways that can change results "
                            "(computed by this application):**")
                for ch in report.logic.result_affecting:
                    st.markdown(f"- {esc(ch.text)}")
            st.caption("Parsing and this comparison cannot decide whether a change is intended. A person must.")
    if report.claims:
        st.warning("Statements in the reply that sound like SQL was run or validated: " + " | ".join(f'"{esc(c)}"' for c in report.claims))
    issues_all = report.all_issues
    shown = [i for i in issues_all if i.code != "not_executed"]
    if shown:
        with st.expander(f"Validation checks ({len(shown)})", expanded=bool(report.errors or report.warnings)):
            st.dataframe(_checks_df(shown), width="stretch", hide_index=True)

    # the review itself
    if report.issues:
        m = st.columns(5)
        for col, sev in zip(m, REVIEW_SEVERITIES):
            col.metric(sev, report.severity_counts.get(sev, 0))
        st.dataframe(pd.DataFrame([{"ID": i.issue_id, "Severity": i.severity or "?", "Dimension": i.dimension,
                                    "Location": i.location, "Issue": i.description} for i in report.issues]),
                     width="stretch", hide_index=True)
    tabs = st.tabs([f"{l}. {LETTER_TITLES[l]}" for l in REVIEW_LETTERS])
    for tab, letter in zip(tabs, REVIEW_LETTERS):
        with tab:
            sec = report.sections.get(letter)
            if sec is None:
                st.error(f"Section {letter} is missing from the reply.")
            else:
                st.markdown(sec.text)

    ca = st.session_state.get(f"{SK}corrected")
    if ca is not None:
        st.markdown("##### Corrected SQL checked by this application")
        a, b, c = st.columns(3)
        a.metric("Errors", len(ca.report.errors))
        b.metric("Findings resolved vs original", len(ca.resolved))
        c.metric("New warnings/errors introduced", len(ca.introduced), delta_color="inverse")
        for f in ca.introduced:
            st.warning(f"Introduced by the correction: [{f.level}] {f.check}: {f.message}")
        if ca.new_notes:
            with st.expander(f"{len(ca.new_notes)} new informational note(s) on the corrected SQL (not regressions)"):
                for f in ca.new_notes:
                    st.caption(f"{f.check}: {f.message}")
        if report.logic and report.logic.comparable:
            st.caption(report.logic.summary + " " + report.logic.note)
    _save_section(svc, report, text)


def _save_section(svc, report, text) -> None:
    hc = svc["handoff"]
    prompt = st.session_state.get(f"{SK}prompt")
    base = report.base
    current = text == st.session_state.get(f"{SK}validated_text") and not base.has_secret_issue
    st.markdown("##### Save this review")
    override = bool(base.errors) and not base.has_secret_issue and st.checkbox(
        "Save anyway although the response contract check reported errors (recorded in history)", key=f"{SK}override")
    remote = False
    if hc.remote_available:
        remote = st.checkbox(f"Also save a copy in Snowflake ({hc.remote_target})", key=f"{SK}remote",
                             value=svc["settings"].save_to_snowflake)
    if base.has_secret_issue:
        st.error("The reply contains credential-like text and cannot be saved.")
    if st.button("Save Result", key=f"{SK}save", disabled=not (current and (not base.errors or override))):
        try:
            saved = hc.save_result(prompt, st.session_state[f"{SK}validated_text"], base, override, remote)
            st.success(f"Saved {len(saved.files)} file(s) to outputs/handoffs/{saved.handoff_id}/")
            if saved.remote is not None:
                (st.success if saved.remote.ok else st.error)(
                    "Snowflake copy saved: " + saved.remote.target if saved.remote.ok else
                    f"Snowflake copy FAILED ({saved.remote.error_category}): {saved.remote.message}")
        except ArtifactError as exc:
            st.error(str(exc))


# ---------------------------------------------------------------------------- tab 4
def _tab_verify(svc) -> None:
    rev, sd = svc["sqlreview"], svc["sqldev"]
    ctx, report = st.session_state.get(f"{SK}ctx"), st.session_state.get(f"{SK}report")
    if ctx is None or report is None or report.status == STATUS_MISSING:
        st.info("Validate a review reply in step 3 first.")
        return
    ca = st.session_state.get(f"{SK}corrected")
    corrected = report.corrected_sql
    st.markdown("#### Compare real results: original vs corrected")
    if not corrected.strip() or ca is None:
        st.info("The reply has no corrected SQL to compare.")
    elif not (ctx.analysis.statements[0].executable and ca.report.statements[0].executable):
        st.warning("Both statements must be single read-only SELECTs to compare their results. DDL/DML can only "
                   "be downloaded and run manually in Snowflake.")
    elif not svc["snowflake"].is_configured:
        st.warning("Snowflake is not configured.")
    else:
        errs = len(ctx.analysis.errors) + len(ca.report.errors)
        ack = st.checkbox(f"I understand the {errs} analysis error(s) and still want to run them", key=f"{SK}cmp_ack") if errs else False
        ok = st.checkbox("I have reviewed both statements and approve running BOTH, read-only", key=f"{SK}cmp_ok")
        if st.button("Run both and compare", type="primary", disabled=not (ok and (ack or not errs))):
            try:
                with st.spinner("Running both queries..."):
                    st.session_state[f"{SK}cmp"] = rev.compare_results(ctx.sql, corrected, ctx.analysis, ca.report, ack)
                st.session_state.pop(f"{SK}cmp_err", None)
            except (ExecutionRefused, SnowflakeServiceError) as exc:
                st.session_state[f"{SK}cmp_err"] = getattr(exc, "message", str(exc))
        if st.session_state.get(f"{SK}cmp_err"):
            st.error(st.session_state[f"{SK}cmp_err"])
        cmp_ = st.session_state.get(f"{SK}cmp")
        if cmp_ is not None:
            m = st.columns(3)
            m[0].metric("Original rows", f"{cmp_.rows_original:,}")
            m[1].metric("Corrected rows", f"{cmp_.rows_corrected:,}")
            m[2].metric("Result sets", {True: "IDENTICAL", False: "DIFFER", None: "INCONCLUSIVE"}[cmp_.identical])
            if cmp_.identical is None:
                st.warning(cmp_.inconclusive_reason)
            elif cmp_.identical:
                st.success("Both queries returned the same rows on the data as it is now (row order ignored). "
                           "That is evidence for today's data only, not proof of equivalence."
                           + ("" if cmp_.columns_match else " Note: column names differ."))
            else:
                st.error("The queries return DIFFERENT results. If the review said the logic is unchanged, it is wrong.")
                a, b = st.columns(2)
                a.markdown("Only in original (sample)"); a.write([list(r) for r in cmp_.only_in_original])
                b.markdown("Only in corrected (sample)"); b.write([list(r) for r in cmp_.only_in_corrected])

    if report.validation_queries:
        st.markdown("#### Validation queries from section G")
        for n, q in enumerate(report.validation_queries, 1):
            with st.container(border=True):
                rep = sd.analyze(q, ctx.load)
                st.markdown(f"**G{n}**")
                st.code(q, language="sql")
                if rep.statements and rep.statements[0].executable:
                    _execute_select(svc, sd, n, q, rep, prefix=f"{SK}g_")
                else:
                    st.warning("Not a single read-only SELECT: download only.")

    st.markdown("#### Download")
    origin_confirmed = report.base.origin_confirmed
    d1, d2, d3 = st.columns(3)
    if corrected.strip() and ca is not None:
        sa = ca.report.statements[0]
        script = sd.export_script([(1, corrected, sa.kind, sa.category, len(ca.report.errors), len(ca.report.warnings))],
                                  LABEL, report.base.handoff_id, origin_confirmed, report.status)
        d1.download_button("Corrected SQL (.sql)", script, file_name="corrected.sql", mime="text/plain",
                           on_click=sd.record_download, args=("corrected",))
    if report.validation_queries:
        rows = []
        for n, q in enumerate(report.validation_queries, 1):
            r = sd.analyze(q, ctx.load).statements[0]
            rows.append((n, q, r.kind, r.category, 0, 0))
        d2.download_button("Validation queries (.sql)", sd.export_script(rows, LABEL, report.base.handoff_id, origin_confirmed,
                                                                         report.status),
                           file_name="validation_queries.sql", mime="text/plain", on_click=sd.record_download, args=("validation",))
    d3.download_button("Full review (.md)", st.session_state.get(f"{SK}validated_text", ""), file_name="review.md",
                       mime="text/markdown", on_click=sd.record_download, args=("review",))
    st.caption("Downloads state their origin and that nothing was executed by this application.")


# --------------------------------------------------------------------------- history
def _tab_history(svc) -> None:
    rev, hc = svc["sqlreview"], svc["handoff"]
    ops = rev.history(100)
    st.markdown("#### Operation history (no SQL text or data is stored)")
    if ops:
        st.dataframe(pd.DataFrame([{"Time (UTC)": r.timestamp, "Operation": r.operation_type, "Status": r.status,
                                    "Duration (ms)": r.duration_ms, "Error category": r.error_category} for r in ops]),
                     width="stretch", hide_index=True)
    else:
        st.info("No review operations yet.")
    mine = [m for m in hc.history() if m.get("workflow") == "SQL_REVIEW"]
    st.markdown("#### Review handoffs")
    if mine:
        st.dataframe(pd.DataFrame([{"Created (UTC)": m.get("created_at"), "Handoff id": m["handoff_id"],
                                    "Status": m.get("status"), "Validation": m.get("validation_status"),
                                    "Origin confirmed": m.get("origin_confirmed"),
                                    "Snowflake copy": m.get("remote_status", "NOT_REQUESTED"),
                                    "Tables": ", ".join(m.get("metadata_tables", []))} for m in mine]),
                     width="stretch", hide_index=True)
    else:
        st.info("No review handoffs yet.")


def render(svc: dict, embedded: bool = False) -> None:
    if not embedded:
        st.markdown('<div class="hero"><h1>SQL Review</h1><p>Have existing SQL reviewed across 11 dimensions by Claude '
                    'Enterprise (manual handoff), then check the reply: original untouched, no silent logic changes, no '
                    'unsupported claims. Prove the correction on real data.</p></div>', unsafe_allow_html=True)
        st.markdown('<div class="banner"><b>AI MODE: MANUAL HANDOFF.</b> No API call is made and Claude cannot run SQL. '
                    'Only a single, reviewed, read-only SELECT can run here, after your approval.</div>', unsafe_allow_html=True)
    t1, t2, t3, t4, t5 = st.tabs(["1 · SQL and context", "2 · Review prompt", "3 · Review reply",
                                  "4 · Verify and export", "History"])
    with t1:
        _tab_sql(svc)
    with t2:
        _tab_prompt(svc)
    with t3:
        _tab_review(svc)
    with t4:
        _tab_verify(svc)
    with t5:
        _tab_history(svc)
