"""ETL Documentation Generator workspace (Streamlit). Manual Claude handoff; only metadata SELECTs run.

Mappings shown here are INFERRED from the SQL and Snowflake metadata. Only a person can mark a row as confirmed.
"""
from __future__ import annotations

import html

import pandas as pd
import streamlit as st

from copilot.services.artifact_service import ArtifactError
from copilot.services.etl_document import INFERENCE_NOTICE, build_markdown
from copilot.services.etl_mapping import CERT_UNCERTAIN, REVIEW_CHOICES, REVIEW_CONFIRMED, REVIEW_NONE
from copilot.services.file_service import ALLOWED_EXTENSIONS, FileServiceError
from copilot.services.prompt_service import PromptError
from copilot.services.response_validator import LABEL, STATUS_INVALID, STATUS_MISSING, STATUS_VALID, STATUS_WARNINGS
from copilot.services.sql_developer_service import TableRef
from copilot.ui.handoff_center import INSTRUCTIONS, copy_button

SK = "etld_"
CERT_ICON = {"INFERRED - DIRECT": "🟦", "INFERRED - DERIVED": "🟪", "UNCERTAIN": "🟨", "UNMAPPED": "🟥"}


def esc(v) -> str:
    return html.escape(str(v))


def _clear(*names: str) -> None:
    for n in names:
        st.session_state.pop(SK + n, None)


def _upload(files, key: str, current: str) -> str:
    up = st.file_uploader("...or upload a file", key=key, type=[e.lstrip(".") for e in ALLOWED_EXTENSIONS])
    if up is None:
        return current
    try:
        loaded = files.read_upload(up.name, up.getvalue())
        st.caption(f"Using uploaded file {loaded.filename} ({loaded.size_bytes:,} bytes).")
        return loaded.text
    except FileServiceError as exc:
        st.error(str(exc))
        return current


def _ref(label: str, key: str, default_db: str, default_schema: str) -> TableRef:
    c = st.columns(3)
    db = c[0].text_input(f"{label} database", key=f"{SK}{key}_db", value=default_db)
    sch = c[1].text_input(f"{label} schema", key=f"{SK}{key}_sch", value=default_schema)
    tbl = c[2].text_input(f"{label} table", key=f"{SK}{key}_tbl")
    return TableRef(db.strip(), sch.strip(), tbl.strip())


# ---------------------------------------------------------------------------- tab 1
def _tab_inputs(svc) -> None:
    etl, files, cfg = svc["etl"], svc["files"], svc["settings"].snowflake
    configured = svc["snowflake"].is_configured
    st.markdown("#### 1. What to document")
    st.caption("Source and target tables are optional: the SQL is parsed and every referenced table is found automatically. "
               "Enter them to make sure their metadata is included.")
    a, b = st.columns(2)
    with a:
        source = _ref("Source", "src", cfg.database, cfg.schema)
    with b:
        target = _ref("Target", "tgt", cfg.database, cfg.schema)
    sql = st.text_area("Transformation SQL (INSERT ... SELECT, MERGE, CREATE ... AS SELECT, or SELECT) *", key=f"{SK}sql", height=240)
    sql = _upload(files, f"{SK}sql_file", sql)
    req = st.text_area("Business requirement", key=f"{SK}req", height=90,
                       placeholder="Why does this ETL exist? What should the target contain? Appears in the document verbatim.")
    existing = st.text_area("Existing documentation (optional)", key=f"{SK}existing", height=100,
                            help="Included in the appendix as unverified, and checked for table names that do not appear in the SQL.")
    existing = _upload(files, f"{SK}existing_file", existing)
    meta = st.checkbox("Read table metadata from Snowflake (INFORMATION_SCHEMA only; no table data is read)", value=configured,
                       key=f"{SK}meta", disabled=not configured)
    if not configured:
        st.warning("Snowflake is not configured. The SQL can still be analysed, but column types, keys, SELECT * expansion and "
                   "unqualified-column resolution need metadata, so more mappings will be UNCERTAIN.")
    if st.button("Analyze SQL and read metadata", type="primary", disabled=not sql.strip()):
        with st.spinner("Parsing the SQL and reading table metadata..."):
            st.session_state[f"{SK}ctx"] = etl.prepare(sql, cfg.database, cfg.schema, req, existing,
                                                       source if source.complete else None, target if target.complete else None,
                                                       load_metadata=bool(meta and configured))
        _clear("decisions", "expl", "prompt", "reply", "expl_origin", "open_q", "saved")
    ctx = st.session_state.get(f"{SK}ctx")
    if ctx is None:
        st.info("Paste the SQL and press the button.")
        return
    for w in ctx.warnings:
        st.warning(w)
    if ctx.script.error and ctx.model is None:
        st.error(ctx.script.error)
        return
    for name, cat, msg in ctx.metadata_errors:
        st.error(f"Metadata not loaded for {name} ({cat}): {msg}")
    c = st.columns(4)
    c[0].metric("Statement", ctx.model.kind if ctx.model else "n/a")
    c[1].metric("Tables with metadata", len(ctx.structures))
    c[2].metric("Target columns mapped", len(ctx.mapping.rows) if ctx.mapping else 0)
    c[3].metric("Uncertain mappings", len(ctx.mapping.uncertain) if ctx.mapping else 0)
    st.info(INFERENCE_NOTICE)
    for w in etl.sensitive_warnings(ctx):
        st.error(w)


# ---------------------------------------------------------------------------- tab 2
def _tab_parsed(svc) -> None:
    ctx = st.session_state.get(f"{SK}ctx")
    if ctx is None or ctx.model is None:
        st.info("Analyze the SQL in step 1 first.")
        return
    m = ctx.model
    st.caption("Everything on this tab is derived from the SQL text with SQLGlot (and metadata where needed to resolve columns).")
    st.markdown("##### Referenced tables")
    st.dataframe(pd.DataFrame([{"Role": t.role, "Table": t.name, "Alias": t.alias, "As written": t.written} for t in m.tables]),
                 width="stretch", hide_index=True)
    c1, c2 = st.columns(2)
    with c1:
        st.markdown("##### Table aliases")
        st.dataframe(pd.DataFrame([{"Alias": a, "Table": t} for a, t in m.table_aliases]) if m.table_aliases
                     else pd.DataFrame({"": ["none"]}), width="stretch", hide_index=True)
    with c2:
        st.markdown("##### Column aliases")
        st.dataframe(pd.DataFrame([{"Alias": a, "Expression": e} for a, e in m.column_aliases]) if m.column_aliases
                     else pd.DataFrame({"": ["none"]}), width="stretch", hide_index=True)
    st.markdown("##### Selected columns and what happens to them")
    st.dataframe(pd.DataFrame([{"#": o.position, "Output": o.name, "Kind": o.kind, "Expression": o.expression,
                                "Source columns": "; ".join(s.text for s in o.sources), "Functions": ", ".join(o.functions),
                                "Uncertain because": "; ".join(o.reasons)} for o in m.outputs]), width="stretch", hide_index=True)
    st.markdown("##### Joins")
    st.dataframe(pd.DataFrame([{"Kind": j.kind, "Table": j.table, "Alias": j.alias, "Condition": j.condition} for j in m.joins])
                 if m.joins else pd.DataFrame({"": ["no joins"]}), width="stretch", hide_index=True)
    st.markdown("##### Filters")
    st.dataframe(pd.DataFrame([{"Clause": f.clause, "Condition": f.text} for f in m.filters]) if m.filters
                 else pd.DataFrame({"": ["no filters"]}), width="stretch", hide_index=True)
    if m.group_by or m.distinct or m.union_branches > 1 or m.ctes:
        st.caption(f"GROUP BY: {', '.join(m.group_by) or '-'} | DISTINCT: {m.distinct} | UNION branches: {m.union_branches} | "
                   f"CTEs: {', '.join(m.ctes) or '-'}")
    if ctx.script.other:
        st.markdown("##### Other statements in the script (not mapped)")
        st.dataframe(pd.DataFrame([{"Kind": k, "Statement": t} for k, t in ctx.script.other]), width="stretch", hide_index=True)
    for n in m.notes:
        st.warning(n)


# ---------------------------------------------------------------------------- tab 3
def _tab_mapping(svc) -> None:
    ctx = st.session_state.get(f"{SK}ctx")
    if ctx is None or ctx.mapping is None:
        st.info("Analyze the SQL in step 1 first.")
        return
    mp = ctx.mapping
    counts = mp.counts()
    c = st.columns(4)
    c[0].metric("Inferred - direct", counts["INFERRED - DIRECT"])
    c[1].metric("Inferred - derived", counts["INFERRED - DERIVED"])
    c[2].metric("Uncertain", counts["UNCERTAIN"])
    c[3].metric("Target columns not loaded", counts["UNMAPPED"])
    st.info(INFERENCE_NOTICE)
    st.caption(f"Basis: {mp.basis}")
    for w in mp.warnings:
        st.warning(w)
    decisions = st.session_state.setdefault(f"{SK}decisions", {})
    expl = st.session_state.setdefault(f"{SK}expl", {})
    only = st.checkbox("Show only uncertain or complex rows", key=f"{SK}only_unc")
    rows = [r for r in mp.rows if not only or r.uncertain or r.complex]
    df = pd.DataFrame([{"Target column": r.target_column, "Type": r.target_type, "Source column(s)": "; ".join(s.split(".", 1)[-1] for s in r.source_columns),
                        "Transformation": r.transformation, "Certainty": f"{CERT_ICON.get(r.certainty, '')} {r.certainty}",
                        "Why uncertain / notes": "; ".join(r.reasons + r.type_notes),
                        "Reviewer decision": decisions.get(r.target_column, REVIEW_NONE),
                        "Manual explanation (not verified)": expl.get(r.target_column, "")} for r in rows])
    st.caption("Reviewer decision and explanation are for a PERSON to fill in. The application never sets them. "
               "'Confirmed by reviewer' means you checked that mapping.")
    edited = st.data_editor(
        df, hide_index=True, width="stretch", key=f"{SK}editor",
        disabled=["Target column", "Type", "Source column(s)", "Transformation", "Certainty", "Why uncertain / notes"],
        column_config={"Reviewer decision": st.column_config.SelectboxColumn(options=list(REVIEW_CHOICES), required=True),
                       "Manual explanation (not verified)": st.column_config.TextColumn(max_chars=600)})
    for _, row in edited.iterrows():
        col = row["Target column"]
        if row["Reviewer decision"] != REVIEW_NONE:
            decisions[col] = row["Reviewer decision"]
        else:
            decisions.pop(col, None)
        text = str(row["Manual explanation (not verified)"] or "").strip()
        if text:
            expl[col] = text
        else:
            expl.pop(col, None)
    confirmed = sum(1 for v in decisions.values() if v == REVIEW_CONFIRMED)
    st.caption(f"{confirmed} of {len(mp.rows)} row(s) confirmed by a reviewer (you).")
    if mp.unmapped_target:
        st.markdown("##### Target columns the SQL does not load")
        st.dataframe(pd.DataFrame([{"Column": u.column, "Type": u.data_type, "Severity": u.severity, "Note": u.message}
                                   for u in mp.unmapped_target]), width="stretch", hide_index=True)
    if mp.extra_outputs:
        st.markdown("##### SELECT columns with no target column")
        st.dataframe(pd.DataFrame([{"Output": o.name, "Expression": o.expression} for o in mp.extra_outputs]), width="stretch", hide_index=True)
    with st.expander(f"Source columns not carried into the target ({len(mp.unused_source)})"):
        st.dataframe(pd.DataFrame([{"Source table": t, "Column": c_, "Used in filter/join": u} for t, c_, u in mp.unused_source]),
                     width="stretch", hide_index=True)


# ---------------------------------------------------------------------------- tab 4
def _tab_handoff(svc) -> None:
    etl = svc["etl"]
    ctx = st.session_state.get(f"{SK}ctx")
    if ctx is None or ctx.mapping is None:
        st.info("Analyze the SQL in step 1 first.")
        return
    items = etl.items_to_explain(ctx)
    st.markdown("#### Ask Claude Enterprise to explain complex logic (manual handoff)")
    st.caption("Only for logic that is complex or uncertain. No API call is made. You copy the prompt, paste it into Claude Enterprise, and "
               "paste the reply back. Explanations are stored as MANUALLY SUPPLIED text and never make a mapping 'confirmed'.")
    if not items:
        st.success("No complex or uncertain mappings were found, so no prompt is needed. You can still document the ETL in step 5.")
    chosen = st.multiselect("Target columns to explain", [r.target_column for r in ctx.mapping.rows],
                            default=items, key=f"{SK}items")
    req = st.text_area("Business requirement (sent to Claude)", key=f"{SK}req_prompt", value=ctx.requirement, height=80)
    if st.button("Generate prompt", type="primary", disabled=not chosen or not req.strip()):
        try:
            st.session_state[f"{SK}prompt"] = etl.create_prompt(ctx, req, chosen, ctx.existing_doc)
            st.session_state[f"{SK}prompt_items"] = list(chosen)
            _clear("reply")
        except (PromptError, ArtifactError, ValueError) as exc:
            st.error(str(exc))
    prompt = st.session_state.get(f"{SK}prompt")
    if prompt is None:
        return
    st.success(f"Prompt ready. Handoff id {prompt.handoff_id} | {len(prompt.text):,} characters | parts: {', '.join(sorted(prompt.supplied_inputs))}")
    for w in prompt.warnings:
        st.warning(w)
    st.code(prompt.text, language="markdown")
    a, b = st.columns(2)
    with a:
        copy_button(prompt.text)
    b.download_button("Download prompt (.md)", prompt.text, file_name=f"{prompt.handoff_id}_etl_prompt.md", mime="text/markdown",
                      on_click=etl.record_download, args=("etl_prompt",))
    with st.expander("How to use Claude Enterprise (manual handoff)"):
        st.markdown(INSTRUCTIONS)

    st.markdown("#### Paste Claude's reply")
    text = st.text_area("Claude's complete reply", key=f"{SK}paste", height=240)
    origin = st.checkbox("I confirm this text was produced by Claude Enterprise in response to this prompt", key=f"{SK}origin")
    if st.button("Validate reply"):
        st.session_state[f"{SK}reply"] = etl.check_reply(prompt, ctx, text, origin, st.session_state.get(f"{SK}prompt_items"))
        st.session_state[f"{SK}pasted"] = text
        st.session_state[f"{SK}origin_ok"] = origin
    reply = st.session_state.get(f"{SK}reply")
    if reply is None:
        return
    if text != st.session_state.get(f"{SK}pasted"):
        st.warning("The text changed after validation. Press 'Validate reply' again.")
    st.markdown(f'<div class="banner"><b>{esc(LABEL)}</b><br>{esc(reply.base.origin_text)}</div>', unsafe_allow_html=True)
    if reply.status == STATUS_MISSING:
        st.error("No reply was pasted.")
        return
    {STATUS_VALID: st.success, STATUS_WARNINGS: st.warning, STATUS_INVALID: st.error}[reply.status](
        f"Reply validation: {reply.status} | {len(reply.errors)} error(s), {len(reply.warnings)} warning(s)")
    if reply.confirmed_claims:
        st.error("The reply calls a mapping confirmed/verified. Mappings here are inferred: " + " | ".join(f'"{c}"' for c in reply.confirmed_claims))
    if reply.execution_claims:
        st.warning("Statements that sound like SQL was run (Claude cannot run SQL): " + " | ".join(f'"{c}"' for c in reply.execution_claims))
    shown = [i for i in reply.all_issues if i.code != "not_executed"]
    if shown:
        order = {"error": 0, "warning": 1, "info": 2}
        with st.expander(f"Validation checks ({len(shown)})", expanded=bool(reply.errors or reply.warnings)):
            st.dataframe(pd.DataFrame([{"Level": i.level.upper(), "Check": i.code, "Finding": i.message}
                                       for i in sorted(shown, key=lambda i: order[i.level])]), width="stretch", hide_index=True)
    if reply.explanations:
        st.markdown("##### Explanations in the reply")
        st.dataframe(pd.DataFrame([{"Target column": e.target_column, "Meaning": e.meaning, "Logic": e.logic, "Confidence": e.confidence,
                                    "Needs confirmation": e.needs_confirmation} for e in reply.explanations.values()]),
                     width="stretch", hide_index=True)
    if reply.disagreements:
        st.warning("Claude's reading differs from the inferred mapping:\n\n" + "\n".join(f"- {d}" for d in reply.disagreements))
    if reply.open_questions:
        st.markdown("##### Open questions for a person")
        for q in reply.open_questions:
            st.markdown(f"- {esc(q)}")
    if reply.status not in (STATUS_MISSING, STATUS_INVALID) and reply.explanations:
        if st.button("Attach these explanations to the documentation (as manually supplied text)"):
            store = st.session_state.setdefault(f"{SK}expl", {})
            for col, e in reply.explanations.items():
                if e.text:
                    store[col] = e.text
            st.session_state[f"{SK}expl_origin"] = (
                f"{LABEL} (handoff {prompt.handoff_id}; origin "
                f"{'confirmed by the user' if st.session_state.get(f'{SK}origin_ok') else 'NOT confirmed'})")
            st.session_state[f"{SK}open_q"] = list(reply.open_questions)
            st.success(f"{len(reply.explanations)} explanation(s) attached. They appear in section 7 and the Excel file as unverified text.")


# ---------------------------------------------------------------------------- tab 5
def _tab_export(svc) -> None:
    etl, cfg = svc["etl"], svc["settings"]
    ctx = st.session_state.get(f"{SK}ctx")
    if ctx is None or ctx.mapping is None:
        st.info("Analyze the SQL in step 1 first.")
        return
    data = etl.document_data(ctx, st.session_state.get(f"{SK}decisions"), st.session_state.get(f"{SK}expl"),
                             st.session_state.get(f"{SK}expl_origin", ""), st.session_state.get(f"{SK}open_q", ()))
    for w in etl.sensitive_warnings(ctx):
        st.error(w)
    st.info(INFERENCE_NOTICE)
    files = etl.export(data)
    safe = "".join(ch if ch.isalnum() else "_" for ch in (data.mapping.target_name or "etl")).strip("_").lower()
    a, b, c = st.columns(3)
    a.download_button("Download documentation (.md)", files["md"], file_name=f"etl_documentation_{safe}.md", mime="text/markdown",
                      type="primary", on_click=etl.record_download, args=("etl_md",))
    b.download_button("Download source-to-target mapping (.xlsx)", files["xlsx"], file_name=f"source_to_target_{safe}.xlsx",
                      mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", on_click=etl.record_download, args=("etl_xlsx",))
    c.download_button("Download SQL reference (.sql)", files["sql"], file_name=f"etl_reference_{safe}.sql", mime="text/plain",
                      on_click=etl.record_download, args=("etl_sql",))
    if st.button("Also save the three files under outputs/documentation/"):
        try:
            paths = etl.save(data, cfg.outputs_dir)
            st.success("Saved: " + ", ".join(p.name for p in paths) + f" in {paths[0].parent.relative_to(cfg.outputs_dir.parent) if cfg.outputs_dir.parent in paths[0].parents else paths[0].parent}")
        except OSError as exc:
            st.error(f"Could not save: {exc}")
    st.markdown("##### Validation queries (generated; not executed)")
    st.caption("Read-only SELECT statements. Run them in the SQL Developer module (it validates and asks for your approval) or in Snowflake.")
    for q in data.queries:
        with st.expander(f"{q.key}. {q.title}"):
            st.markdown(q.purpose + "\n\n_Expectation:_ " + q.expectation)
            st.code(q.sql + ";", language="sql")
    with st.expander("Preview of the documentation", expanded=False):
        st.markdown(build_markdown(data))


def _tab_history(svc) -> None:
    ops = svc["etl"].history()
    st.markdown("#### Operation history (no SQL, names or content are stored)")
    if ops:
        st.dataframe(pd.DataFrame([{"Time (UTC)": r.timestamp, "Operation": r.operation_type, "Status": r.status,
                                    "Duration (ms)": r.duration_ms, "Error category": r.error_category} for r in reversed(ops)]),
                     width="stretch", hide_index=True)
    else:
        st.info("No ETL documentation operations yet.")


def render(svc: dict) -> None:
    st.markdown('<div class="hero"><h1>ETL Documentation Generator</h1><p>Parse your transformation SQL, read the real source and '
                'target metadata, derive an inferred source-to-target mapping, mark what is uncertain, and export a Markdown document, '
                'an Excel mapping and a SQL reference.</p></div>', unsafe_allow_html=True)
    st.markdown('<div class="banner"><b>AI MODE: MANUAL HANDOFF.</b> No API call is made. <b>Inferred mappings are not confirmed '
                'mappings.</b> Only metadata is read from Snowflake; your SQL is never executed here.</div>', unsafe_allow_html=True)
    tabs = st.tabs(["1 · Inputs", "2 · Parsed SQL", "3 · Mapping", "4 · Claude handoff", "5 · Document and export", "History"])
    for tab, fn in zip(tabs, (_tab_inputs, _tab_parsed, _tab_mapping, _tab_handoff, _tab_export, _tab_history)):
        with tab:
            fn(svc)
