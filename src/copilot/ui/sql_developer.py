"""SQL Developer page (Streamlit). Manual Claude handoff; read-only execution of approved single SELECTs only."""
from __future__ import annotations

import html

import pandas as pd
import streamlit as st

from copilot.services.artifact_service import ArtifactError
from copilot.services.file_service import ALLOWED_EXTENSIONS, FileServiceError
from copilot.services.prompt_service import PromptError
from copilot.services.response_validator import LABEL, STATUS_INVALID, STATUS_MISSING, STATUS_VALID, STATUS_WARNINGS
from copilot.services.snowflake_service import SnowflakeServiceError, privileged_role_warning
from copilot.services.sql_analysis import DISCLAIMER, ERROR, INFO, WARNING
from copilot.services.sql_developer_service import (
    PREVIEW_DEFAULT_ROWS, ExecutionRefused, SqlDeveloperService, StructureLoad, TableRef, extract_sql_blocks,
    split_statements,
)
from copilot.ui.handoff_center import INSTRUCTIONS, copy_button
from copilot.utils.helpers import format_duration_ms

SK = "sqld_"      # session-state prefix
STATUS_COLORS = {"match": "#1f6f4a", "compatible": "#2a7f62", "needs_cast": "#8a6d1d", "lossy": "#a1472f",
                 "incompatible": "#a12f2f", "only_in_source": "#2f5f9e", "only_in_target": "#2f5f9e",
                 "name_suggestion": "#5b4a9e"}
STATUS_TEXT = {"match": "match", "compatible": "compatible", "needs_cast": "needs cast", "lossy": "lossy",
               "incompatible": "incompatible", "only_in_source": "only in source", "only_in_target": "only in target",
               "name_suggestion": "name suggestion (unverified)"}
LEVEL_ICON = {ERROR: "ERROR", WARNING: "WARNING", INFO: "info"}


def esc(v) -> str:
    return html.escape(str(v))


def pill(text: str, kind: str = "info") -> str:
    return f'<span class="pill {kind}">{esc(text)}</span>'


# ------------------------------------------------------------------ table selector
def _table_selector(svc, side: str, defaults: tuple) -> TableRef:
    meta = svc["metadata"]
    st.markdown(f"##### {side.title()} table")
    db = st.text_input("Database", value=defaults[0], key=f"{SK}{side}_db")
    if st.button("Browse database", key=f"{SK}{side}_browse", help="Loads the schemas and tables you can see"):
        try:
            schemas, tables = meta.browse_database(db)
            st.session_state[f"{SK}browse_{side}"] = (db.strip().upper(), schemas, tables)
        except (SnowflakeServiceError, ValueError) as exc:
            st.error(getattr(exc, "message", str(exc)))
    browse = st.session_state.get(f"{SK}browse_{side}")
    if browse and browse[0] == db.strip().upper() and browse[1]:
        schema = st.selectbox("Schema", browse[1], key=f"{SK}{side}_schema_sel",
                              index=browse[1].index(defaults[1].upper()) if defaults[1].upper() in browse[1] else 0)
        names = [n for s, n, _ in browse[2] if s == schema]
        if names:
            table = st.selectbox("Table or view", names, key=f"{SK}{side}_table_sel")
        else:
            table = st.text_input("Table or view", value="", key=f"{SK}{side}_table_txt")
            st.caption("No tables or views are visible in this schema.")
    else:
        schema = st.text_input("Schema", value=defaults[1], key=f"{SK}{side}_schema")
        table = st.text_input("Table or view", value=defaults[2], key=f"{SK}{side}_table")
    return TableRef(db, schema, table)


# ----------------------------------------------------------------- structure views
def _columns_df(structure) -> pd.DataFrame:
    pk = {c.upper() for c in structure.primary_key}
    return pd.DataFrame([{"#": c.position, "Column": c.name, "Type": c.display_type,
                          "Nullable": "YES" if c.nullable else "NO",
                          "Key": "PK (declared)" if c.name.upper() in pk else "", "Default": c.default}
                         for c in structure.columns])


def _show_structure(structure, title: str) -> None:
    rows = f"{structure.row_count:,}" if structure.row_count is not None else "n/a"
    st.markdown(f"**{esc(title)}**: `{structure.qualified}`  |  {structure.table_type}  |  "
                f"{len(structure.columns)} columns  |  ~{rows} rows (Snowflake metadata)")
    st.dataframe(_columns_df(structure), width="stretch", hide_index=True, height=min(420, 38 * (len(structure.columns) + 1)))
    for n in structure.notes:
        st.caption(n)
    if structure.primary_key:
        st.caption("Declared primary keys are informational in Snowflake: they are not enforced, so duplicates can exist.")


def _show_comparison(comp) -> None:
    c = comp.counts
    m = st.columns(6)
    m[0].metric("Matched by name", c["matched"])
    m[1].metric("Exact type match", c["match"] + c["compatible"])
    m[2].metric("Need a cast", c["needs_cast"])
    m[3].metric("Lossy / incompatible", c["lossy"] + c["incompatible"])
    m[4].metric("Only in source", c["only_in_source"])
    m[5].metric("Only in target", c["only_in_target"])
    df = pd.DataFrame([{"Status": STATUS_TEXT.get(r.status, r.status), "Source column": r.source_column,
                        "Source type": r.source_type, "Target column": r.target_column, "Target type": r.target_type,
                        "Notes": " | ".join(x for x in (r.detail, r.nullability) if x), "_s": r.status}
                       for r in comp.rows])
    styled = df.drop(columns="_s").style.apply(
        lambda col: [f"background-color:{STATUS_COLORS.get(s, '#334')};color:white" for s in df["_s"]]
        if col.name == "Status" else [""] * len(df), axis=0)
    st.dataframe(styled, width="stretch", hide_index=True)
    st.caption("Matching is by column name. 'Name suggestion' rows are string similarity only and are not "
               "confirmed mappings. Type rules describe Snowflake's implicit conversions, not your data.")


# ------------------------------------------------------------------- analysis views
def _findings_df(findings) -> pd.DataFrame:
    return pd.DataFrame([{"Level": LEVEL_ICON[f.level], "Check": f.check, "Finding": f.message, "Suggestion": f.hint}
                         for f in findings])


def _show_analysis(svc, load, idx: int, sql: str, rep, prefix: str = SK) -> None:
    sa = rep.statements[0] if rep.statements else None
    if sa is None:
        return
    errs, warns = len(rep.errors), len(rep.warnings)
    badges = (pill(sa.kind, "info") + " " + pill(sa.category, "ok" if sa.category == "SELECT" else "warn") + " " +
              pill("syntax OK" if rep.syntax_valid else "SYNTAX ERROR", "ok" if rep.syntax_valid else "bad") + " " +
              pill(f"{rep.statement_count} statement(s)", "ok" if rep.statement_count == 1 else "warn") + " " +
              pill("runnable here (read-only SELECT)" if sa.executable else "NOT runnable here", "ok" if sa.executable else "warn") + " " +
              pill(f"{errs} error(s)", "bad" if errs else "ok") + " " + pill(f"{warns} warning(s)", "warn" if warns else "ok"))
    st.markdown(f"**Block {idx}**<br>{badges}", unsafe_allow_html=True)
    st.code(sql, language="sql")
    shown = [f for f in rep.findings if not (f.check == "classification" and f.level == INFO and sa.executable)]
    if shown:
        st.dataframe(_findings_df(shown), width="stretch", hide_index=True)
    else:
        st.success("No findings from the structural checks. This does not prove the SQL is correct.")
    for c in rep.candidates:
        key = f"{prefix}probe_{idx}_{c.table}_{'_'.join(c.columns)}"
        with st.expander(f"Check key uniqueness in the real data: {c.table}({', '.join(c.columns)})"):
            st.caption("Runs a read-only aggregate query on this table. Snowflake does not enforce keys, so declared "
                       "keys can still hold duplicates." + (" (Declared as a primary key.)" if c.declared_pk else ""))
            if st.button("Run uniqueness check", key=key):
                struct = next((s for s in (load.structures if load else []) if s.qualified == c.table), None)
                if struct is None:
                    st.error("Structure for this table is not loaded.")
                else:
                    try:
                        st.session_state[key + "_res"] = svc["sqldev"].probe_duplicates(struct, c.columns)
                    except SnowflakeServiceError as exc:
                        st.error(exc.message)
            probe = st.session_state.get(key + "_res")
            if probe is not None:
                if probe.is_unique:
                    st.success(f"Unique: {probe.total_rows:,} rows, {probe.distinct_keys:,} distinct key values "
                               f"({probe.null_key_rows:,} rows with a NULL key part).")
                else:
                    st.warning(f"NOT unique: {probe.keys_with_duplicates:,} key value(s) repeat, adding "
                               f"{probe.extra_rows:,} extra row(s) out of {probe.total_rows:,}. A join on this key "
                               f"multiplies those rows. Sample repeated keys (key, count): {list(probe.samples)}")


# ----------------------------------------------------------------------------- tabs
def _tab_define(svc, settings) -> None:
    sd = svc["sqldev"]
    cfg = settings.snowflake
    st.markdown("#### Source and target")
    st.caption("Metadata is read live from Snowflake's INFORMATION_SCHEMA (columns, types, nullability, declared "
               "keys). Nothing is guessed: a table that cannot be found is reported with Snowflake's message.")
    c1, c2 = st.columns(2)
    with c1:
        src = _table_selector(svc, "source", (cfg.database, cfg.schema, ""))
    with c2:
        use_target = st.checkbox("Define a target table", value=True, key=f"{SK}use_target")
        tgt = _table_selector(svc, "target", (cfg.database, "", "")) if use_target else None
    if not svc["snowflake"].is_configured:
        st.warning("Snowflake is not configured, so metadata cannot be retrieved. You can still analyse SQL "
                   "without metadata in step 3.")
    if st.button("Retrieve metadata and compare", type="primary", disabled=not svc["snowflake"].is_configured):
        with st.spinner("Reading structures from Snowflake..."):
            st.session_state[f"{SK}load"] = sd.load_structures(src, tgt)
        for k in ("prompt", "analyses", "report", "validated_text"):
            st.session_state.pop(SK + k, None)
    load: StructureLoad | None = st.session_state.get(f"{SK}load")
    if load is None:
        st.info("Choose the source (and optionally target) table, then retrieve its metadata.")
        return
    for side, cat, msg in load.errors:
        st.error(f"**{side.title()}** ({cat}): {msg}")
    if load.source is not None:
        ca, cb = st.columns(2)
        with ca:
            _show_structure(load.source, "Source")
        with cb:
            if load.target is not None:
                _show_structure(load.target, "Target")
            elif tgt is not None:
                st.info("No target structure is loaded.")
    if load.comparison is not None:
        st.markdown("#### Source vs target structure")
        _show_comparison(load.comparison)


def _tab_prompt(svc) -> None:
    sd, files = svc["sqldev"], svc["files"]
    load: StructureLoad | None = st.session_state.get(f"{SK}load")
    if load is None or load.source is None:
        st.info("Retrieve the source metadata in step 1 first. The prompt is built from the real structures.")
        return
    st.markdown("#### Describe what you need")
    req = st.text_area("Business requirement *", key=f"{SK}req", height=130,
                       placeholder="For example: Load all HIGH and CRITICAL alerts from 2025 into the fact table, "
                                   "enriched with customer region.")
    existing = st.text_area("Existing SQL (optional)", key=f"{SK}existing", height=120)
    up = st.file_uploader("...or upload existing SQL", key=f"{SK}existing_file", type=[e.lstrip(".") for e in ALLOWED_EXTENSIONS])
    if up is not None:
        try:
            existing = files.read_upload(up.name, up.getvalue()).text
            st.caption(f"Using uploaded file {up.name}.")
        except FileServiceError as exc:
            st.error(str(exc))
    constraints = st.text_area("Additional constraints (optional)", key=f"{SK}constraints", height=90,
                               placeholder="For example: no CTEs, last 12 months only, must be idempotent.")
    if st.button("Generate Claude prompt", type="primary"):
        try:
            st.session_state[f"{SK}prompt"] = sd.create_prompt(
                load, {"requirement": req, "existing_sql": existing, "constraints": constraints})
        except (PromptError, ValueError) as exc:
            st.error(str(exc))
        except ArtifactError as exc:
            st.error(f"Could not record the handoff: {exc}")
    prompt = st.session_state.get(f"{SK}prompt")
    if prompt is None:
        return
    st.success(f"Prompt ready. Handoff id {prompt.handoff_id} | {len(prompt.text):,} characters")
    for w in prompt.warnings:
        st.warning(w)
    st.code(prompt.text, language="markdown")
    a, b = st.columns(2)
    with a:
        copy_button(prompt.text)
    b.download_button("Download prompt (.md)", prompt.text, file_name=f"{prompt.handoff_id}_prompt.md",
                      mime="text/markdown", on_click=sd.record_download, args=("prompt",))
    with st.expander("How to use Claude Enterprise (manual handoff)", expanded=True):
        st.markdown(INSTRUCTIONS)


def _tab_response(svc) -> None:
    sd, hc = svc["sqldev"], svc["handoff"]
    load: StructureLoad | None = st.session_state.get(f"{SK}load")
    prompt = st.session_state.get(f"{SK}prompt")
    mode = st.radio("What are you providing?", ["Claude's reply to the generated prompt", "SQL only (I already have SQL)"],
                    horizontal=True, key=f"{SK}mode")
    claude_mode = mode.startswith("Claude")
    text = st.text_area("Paste here", key=f"{SK}paste", height=260,
                        placeholder="Paste the complete reply from Claude Enterprise." if claude_mode
                        else "Paste one SQL statement (or a script).")
    origin = False
    if claude_mode:
        origin = st.checkbox("I confirm this text was produced by Claude Enterprise in response to this prompt",
                             key=f"{SK}origin")
        if prompt is None:
            st.info("Generate the prompt in step 2 first, or switch to 'SQL only'.")
    if load is None or load.source is None:
        st.caption("No metadata is loaded: only syntax, statement count and classification can be checked.")
    if st.button("Validate and analyze", type="primary", disabled=(claude_mode and prompt is None)):
        report = None
        if claude_mode:
            report = hc.submit_and_validate(prompt, text, origin)
            blocks = [b.sql for b in report.sql_blocks]
        else:
            blocks = extract_sql_blocks(text)
        st.session_state[f"{SK}report"] = report
        st.session_state[f"{SK}validated_text"] = text
        st.session_state[f"{SK}mode_used"] = claude_mode
        statements = [piece for block in blocks for piece in split_statements(block)]
        st.session_state[f"{SK}split_note"] = (len(statements) - len(blocks)) if len(statements) > len(blocks) else 0
        st.session_state[f"{SK}analyses"] = [(i, sql, sd.analyze(sql, load)) for i, sql in enumerate(statements, 1)]
        for k in ("approval", "results", "explain"):
            st.session_state.pop(SK + k, None)
    analyses = st.session_state.get(f"{SK}analyses")
    if analyses is None:
        return
    report, used_claude = st.session_state.get(f"{SK}report"), st.session_state.get(f"{SK}mode_used")
    if text != st.session_state.get(f"{SK}validated_text"):
        st.warning("The text changed after it was analysed. Press 'Validate and analyze' again.")
    if used_claude and report is not None:
        st.markdown(f'<div class="banner"><b>{esc(LABEL)}</b><br>{esc(report.origin_text)}</div>', unsafe_allow_html=True)
        fn = {STATUS_VALID: st.success, STATUS_WARNINGS: st.warning, STATUS_INVALID: st.error,
              STATUS_MISSING: st.error}[report.status]
        fn(f"Response structure: {report.status} | sections {len(report.sections)}/4 | SQL blocks {len(report.sql_blocks)}")
        for i in report.issues:
            if i.level == "error":
                st.error(i.message)
            elif i.level == "warning":
                st.warning(i.message)
    elif not used_claude:
        st.markdown('<div class="banner"><b>USER-PROVIDED SQL</b><br>Not part of a Claude handoff; no origin is '
                    'claimed.</div>', unsafe_allow_html=True)
    if not analyses:
        st.error("No SQL was found in the pasted text.")
        return
    if st.session_state.get(f"{SK}split_note"):
        st.info("A block contained several statements. They are listed separately below (reformatted), and each is "
                "analysed, exported and approved on its own. At most one read-only SELECT is ever run at a time.")
    st.info(DISCLAIMER)
    _offer_extra_tables(svc, load, analyses)
    analyses = st.session_state.get(f"{SK}analyses")
    for idx, sql, rep in analyses:
        with st.container(border=True):
            _show_analysis(svc, load, idx, sql, rep)
    _save_section(svc, report, used_claude, text)


def _offer_extra_tables(svc, load, analyses) -> None:
    """Claude's SQL often joins tables other than the chosen source/target. Offer to read their real structure
    and re-run the checks, so column checks are not silently skipped for them."""
    sd = svc["sqldev"]
    if load is None:
        return
    refs = sd.unknown_table_refs([a[2] for a in analyses], load)
    for name, cat, msg in load.extra_errors:
        st.error(f"Could not load {name} ({cat}): {msg}")
    if not refs:
        return
    names = ", ".join(f"{r.schema}.{r.table}".upper() for r in refs)
    st.warning(f"The SQL references {len(refs)} table(s) whose structure is not loaded ({names}). Column, join "
               f"and type checks involving them are skipped until their metadata is read.")
    if st.button(f"Load metadata for {len(refs)} referenced table(s) and re-check", key=f"{SK}load_extra"):
        with st.spinner("Reading structures..."):
            sd.load_additional(load, refs)
        st.session_state[f"{SK}analyses"] = [(i, sql, sd.analyze(sql, load)) for i, sql, _ in analyses]
        st.rerun()


def _save_section(svc, report, used_claude, text) -> None:
    hc = svc["handoff"]
    prompt = st.session_state.get(f"{SK}prompt")
    if not used_claude or report is None or prompt is None or report.status == STATUS_MISSING:
        return
    st.markdown("#### Save this handoff")
    current = text == st.session_state.get(f"{SK}validated_text") and not report.has_secret_issue
    override = bool(report.errors) and not report.has_secret_issue and st.checkbox(
        "Save anyway although the response validation reported errors (recorded in history)", key=f"{SK}override")
    also_remote = False
    if hc.remote_available:
        also_remote = st.checkbox(f"Also save a copy in Snowflake ({hc.remote_target})", key=f"{SK}remote",
                                  value=svc["settings"].save_to_snowflake)
    can = current and (not report.errors or override)
    if report.has_secret_issue:
        st.error("The response contains credential-like text and cannot be saved.")
    if st.button("Save Result", disabled=not can, key=f"{SK}save"):
        try:
            saved = hc.save_result(prompt, st.session_state[f"{SK}validated_text"], report, override, also_remote)
            st.success(f"Saved {len(saved.files)} file(s) to outputs/handoffs/{saved.handoff_id}/")
            if saved.remote is not None:
                (st.success if saved.remote.ok else st.error)(
                    f"Snowflake copy {'saved: ' + saved.remote.target if saved.remote.ok else 'FAILED (' + saved.remote.error_category + '): ' + saved.remote.message}")
        except ArtifactError as exc:
            st.error(str(exc))


def _tab_execute(svc) -> None:
    sd = svc["sqldev"]
    analyses = st.session_state.get(f"{SK}analyses")
    if not analyses:
        st.info("Analyse some SQL in step 3 first.")
        return
    used_claude = st.session_state.get(f"{SK}mode_used")
    report = st.session_state.get(f"{SK}report")
    provenance = LABEL if used_claude else "USER-PROVIDED SQL"
    labels = [f"{i}. {rep.statements[0].kind} ({rep.statements[0].category}): " + " ".join(sql.split())[:70]
              for i, sql, rep in analyses]
    pick = st.selectbox("Statement", range(len(analyses)), format_func=lambda n: labels[n], key=f"{SK}pick")
    idx, sql, rep = analyses[pick]
    sa = rep.statements[0]
    st.markdown(pill(sa.kind) + " " + pill(sa.category, "ok" if sa.category == "SELECT" else "warn"), unsafe_allow_html=True)
    st.code(sql, language="sql")

    if sa.executable:
        _execute_select(svc, sd, idx, sql, rep)
    else:
        st.error(("This statement is not a single read-only SELECT, so it cannot be executed by this application. "
                  if rep.statement_count == 1 else
                  f"The input holds {rep.statement_count} statements; only one read-only SELECT could run, and not "
                  f"from a multi-statement input. ")
                 + "DDL and DML stay as downloadable scripts: review them, then run them manually in Snowflake "
                   "(for example in Snowsight), outside this application.")

    st.markdown("#### Download")
    def row(a): return (a[0], a[1], a[2].statements[0].kind, a[2].statements[0].category, len(a[2].errors), len(a[2].warnings))
    one = sd.export_script([row(analyses[pick])], provenance, report.handoff_id if report else "",
                           bool(report and report.origin_confirmed), report.status if report else "")
    allt = sd.export_script([row(a) for a in analyses], provenance, report.handoff_id if report else "",
                            bool(report and report.origin_confirmed), report.status if report else "")
    d1, d2 = st.columns(2)
    d1.download_button("Download this statement (.sql)", one, file_name=f"statement_{idx}.sql", mime="text/plain",
                       on_click=sd.record_download, args=("statement",))
    d2.download_button("Download all statements (.sql)", allt, file_name="sql_developer_export.sql", mime="text/plain",
                       on_click=sd.record_download, args=("script",))
    st.caption("Downloaded files state their origin and that nothing was executed. DDL/DML carry a REVIEW REQUIRED marker.")


def _execute_select(svc, sd, idx, sql, rep, prefix: str = SK) -> None:
    st.markdown("#### Validate with Snowflake, then run (read-only)")
    k = f"{prefix}{idx}_"
    if not svc["snowflake"].is_configured:
        st.warning("Snowflake is not configured; nothing can be run.")
        return
    role_warning = privileged_role_warning(getattr(svc["settings"].snowflake, "role", ""))
    if role_warning:
        st.warning(role_warning)
    c1, c2 = st.columns([2, 3])
    with c1:
        if st.button("Compile check in Snowflake (EXPLAIN)", key=k + "explain",
                     help="Snowflake compiles the query and reports unknown columns or objects. Nothing is run."):
            try:
                st.session_state[k + "explain_res"] = sd.explain(sql)
            except SnowflakeServiceError as exc:
                st.error(exc.message)
    ex = st.session_state.get(k + "explain_res")
    with c2:
        if ex is not None:
            if ex.ok:
                st.success("Snowflake compiled the query successfully (nothing was run).")
                with st.expander("Query plan (EXPLAIN)"):
                    st.code(ex.plan_text or "(empty)")
            else:
                st.error(f"Snowflake rejected the query ({ex.error_category}): {ex.message}")
    ack = False
    if rep.errors:
        st.warning(f"The static analysis reported {len(rep.errors)} error(s) for this statement. Snowflake's compile "
                   f"check above is the authority, but a cartesian join or similar can still burn warehouse time.")
        ack = st.checkbox(f"I understand the {len(rep.errors)} analysis error(s) and still want to run it",
                          key=k + "ack")
    preview = st.number_input("Preview limit (rows; 0 = run the query unchanged, still capped by the row limit)",
                              min_value=0, max_value=10000, value=PREVIEW_DEFAULT_ROWS, step=50, key=k + "preview")
    approved = st.checkbox("I have reviewed this exact statement and approve its read-only execution",
                           key=k + "approve")
    if st.button("Execute SELECT", type="primary", disabled=not (approved and (ack or not rep.errors)), key=k + "run"):
        try:
            approval = sd.approve(sql, rep, ack)
            with st.spinner("Running in Snowflake..."):
                st.session_state[k + "result"] = sd.execute(sql, approval, int(preview) or None)
            st.session_state.pop(k + "result_err", None)
        except ExecutionRefused as exc:
            st.session_state[k + "result_err"] = str(exc)
            st.session_state.pop(k + "result", None)
        except SnowflakeServiceError as exc:
            st.session_state[k + "result_err"] = f"Snowflake error ({exc.error_category}): {exc.message}"
            st.session_state.pop(k + "result", None)
    if st.session_state.get(k + "result_err"):
        st.error(st.session_state[k + "result_err"])
    res = st.session_state.get(k + "result")
    if res is not None:
        m = st.columns(4)
        m[0].metric("Rows returned", f"{res.row_count:,}")
        m[1].metric("Columns", len(res.columns))
        m[2].metric("Truncated at row cap", "yes" if res.truncated else "no")
        m[3].metric("Duration", format_duration_ms(res.duration_ms))
        df = pd.DataFrame(list(res.rows), columns=list(res.columns))
        st.dataframe(df, width="stretch", hide_index=True)
        st.caption("Actual rows returned by Snowflake for this statement"
                   + (f" (preview limited to {int(preview)} rows)" if preview else "")
                   + (f"; result capped at {res.max_rows:,} rows" if res.truncated else "")
                   + ". Whether they are the RIGHT rows is for you to judge.")
        st.download_button("Download results (.csv)", df.to_csv(index=False), file_name=f"results_{idx}.csv",
                           mime="text/csv", key=k + "csv", on_click=sd.record_download, args=("results",))


def _tab_history(svc) -> None:
    sd, hc = svc["sqldev"], svc["handoff"]
    st.markdown("#### Operation history (audit: no SQL text or data is stored)")
    ops = sd.history(100)
    if ops:
        st.dataframe(pd.DataFrame([{"Time (UTC)": r.timestamp, "Operation": r.operation_type, "Status": r.status,
                                    "Duration (ms)": r.duration_ms, "Error category": r.error_category,
                                    "Operation id": r.operation_id} for r in ops]), width="stretch", hide_index=True)
    else:
        st.info("No SQL Developer operations recorded yet.")
    st.markdown("#### Claude handoffs for SQL generation")
    mine = [m for m in hc.history() if m.get("workflow") == "SQL_GENERATION"]
    if mine:
        st.dataframe(pd.DataFrame([{"Created (UTC)": m.get("created_at"), "Handoff id": m["handoff_id"],
                                    "Status": m.get("status"), "Validation": m.get("validation_status"),
                                    "Origin confirmed": m.get("origin_confirmed"), "SQL blocks": m.get("sql_blocks"),
                                    "Snowflake copy": m.get("remote_status", "NOT_REQUESTED"),
                                    "Tables": ", ".join(m.get("metadata_tables", []))} for m in mine]),
                     width="stretch", hide_index=True)
    else:
        st.info("No SQL generation handoffs yet.")


def render(svc: dict) -> None:
    settings = svc["settings"]
    st.markdown('<div class="hero"><h1>SQL Developer</h1><p>Retrieve real source and target structures, compare them, '
                'build a Claude prompt, analyse the SQL that comes back, and run approved read-only SELECTs.</p></div>',
                unsafe_allow_html=True)
    st.markdown('<div class="banner"><b>AI MODE: MANUAL HANDOFF.</b> No API call is made. Only a single, reviewed, '
                'read-only SELECT can run in this application. DDL and DML are download-only and must be run '
                'manually in Snowflake.</div>', unsafe_allow_html=True)
    t1, t2, t3, t4, t5 = st.tabs(["1 · Define and inspect", "2 · Claude prompt", "3 · Response and analysis",
                                  "4 · Execute and export", "History"])
    with t1:
        _tab_define(svc, settings)
    with t2:
        _tab_prompt(svc)
    with t3:
        _tab_response(svc)
    with t4:
        _tab_execute(svc)
    with t5:
        _tab_history(svc)
