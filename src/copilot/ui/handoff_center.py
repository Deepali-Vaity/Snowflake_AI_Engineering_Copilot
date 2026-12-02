"""Claude Handoff Center page (Streamlit).

Manual handoff only: the app builds a prompt, the USER copies it into Claude Enterprise and pastes the
reply back. Nothing here calls an AI, and pasted SQL is validated but never executed (there is no run button).
"""
from __future__ import annotations

import html
import json

import pandas as pd
import streamlit as st
import streamlit.components.v1 as components

from copilot.services.artifact_service import ArtifactError
from copilot.services.file_service import ALLOWED_EXTENSIONS, FileServiceError
from copilot.services.handoff_templates import DEFAULT_BUSINESS_CONTEXT, TEMPLATES
from copilot.services.prompt_builder import MetadataContext, metadata_from_snapshot
from copilot.services.prompt_service import PromptError
from copilot.services.response_validator import (
    LABEL, STATUS_INVALID, STATUS_MISSING, STATUS_VALID, STATUS_WARNINGS,
)

INSTRUCTIONS = """
1. Press **Copy Prompt** (or use the copy icon on the prompt box, or Download).
2. Open **your organisation's approved Claude Enterprise** in your browser and sign in as usual.
3. Start a **new chat** and paste the prompt. Do not add credentials or client-confidential data.
4. Send it and wait for the **complete** reply (it must end with `<<END-OF-RESPONSE>>`).
5. Copy the **whole** reply and paste it into the box below.
6. Tick the origin box only if the text really came from Claude Enterprise, then press **Validate Response**.
"""

_STATE_KEYS = ("hc_prompt", "hc_report", "hc_validated_text", "hc_saved")


def _clear_state() -> None:
    for k in _STATE_KEYS:
        st.session_state.pop(k, None)


def script_safe_json(text: str) -> str:
    """JSON string literal that is safe inside an inline <script>. The prompt contains user input and
    Snowflake object names, so < > & are escaped to \\uXXXX: no tag, comment or </script> can be formed."""
    return (json.dumps(text).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
            .replace("\u2028", "\\u2028").replace("\u2029", "\\u2029"))


def copy_button(text: str, label: str = "Copy Prompt") -> None:
    """Clipboard button. Browsers may block clipboard access in embedded frames; a fallback message points
    to the copy icon on the code box and the Download button."""
    payload = script_safe_json(text)
    markup = f"""
<button id="b" style="background:#3b9eff;color:#06142b;border:0;border-radius:6px;padding:8px 16px;
 font-weight:700;cursor:pointer;font-family:sans-serif">{html.escape(label)}</button>
<span id="m" style="margin-left:10px;color:#9fb6d9;font-family:sans-serif;font-size:13px"></span>
<script>
const t = {payload}; const m = document.getElementById('m');
function ok() {{ m.textContent = 'Copied to clipboard.'; }}
function fail() {{ m.textContent = 'Browser blocked copying: use the copy icon on the prompt box or Download.'; }}
document.getElementById('b').onclick = async () => {{
  try {{ await navigator.clipboard.writeText(t); ok(); }}
  catch (e) {{
    const ta = document.createElement('textarea'); ta.value = t; document.body.appendChild(ta); ta.select();
    try {{ document.execCommand('copy') ? ok() : fail(); }} catch (e2) {{ fail(); }}
    document.body.removeChild(ta);
  }}
}};
</script>"""
    if hasattr(st, "iframe"):                 # st.components.v1.html is deprecated in current Streamlit
        st.iframe(markup, height=52)
    else:                                     # older Streamlit
        components.html(markup, height=52)


def _collect_inputs(tpl, files) -> dict:
    values = {}
    for spec in tpl.inputs:
        key = f"hc_in_{tpl.key}_{spec.name}"
        label = spec.label + (" *" if spec.required else "")
        if spec.multiline:
            text = st.text_area(label, key=key, height=120 if spec.name == "requirement" else 150,
                                help=spec.help or None)
        else:
            text = st.text_input(label, key=key, help=spec.help or None)
        if spec.allow_file:
            up = st.file_uploader(f"...or upload a text file for '{spec.label}'", key=f"{key}_file",
                                  type=[e.lstrip(".") for e in ALLOWED_EXTENSIONS])
            if up is not None:
                try:
                    loaded = files.read_upload(up.name, up.getvalue())
                    text = loaded.text
                    st.caption(f"Using uploaded file {loaded.filename} ({loaded.size_bytes:,} bytes) instead "
                               f"of the text box.")
                except FileServiceError as exc:
                    st.error(str(exc))
        values[spec.name] = text
    return values


def _metadata_section(tpl) -> MetadataContext:
    snap = st.session_state.get("explorer_snapshot")
    manual = ""
    ctx = MetadataContext()
    if snap is not None and snap.tables:
        names = [f"{t.schema}.{t.name}" for t in snap.tables]
        st.caption(f"Live Snowflake metadata for {snap.database}, retrieved {snap.retrieved_at} UTC "
                   f"(from the Snowflake Explorer). Only structure is sent, never row data.")
        c1, c2 = st.columns(2)
        src = c1.multiselect("Source tables", names, key=f"hc_src_{tpl.key}",
                             help="Required for best results" if tpl.needs_source_metadata else "Optional")
        tgt = c2.multiselect("Target tables", names, key=f"hc_tgt_{tpl.key}",
                             help="Required for best results" if tpl.needs_target_metadata else "Optional")
        lineage = st.checkbox("Include known lineage for these tables", value=True, key="hc_lineage")
        try:
            ctx = metadata_from_snapshot(snap, src, tgt, lineage)
        except PromptError as exc:
            st.error(str(exc))
    else:
        st.info("No Snowflake metadata is loaded. Open **Snowflake Explorer** and press *Load metadata* to "
                "attach real table and column structure, or describe the objects manually below.")
    with st.expander("Manual metadata notes (optional; sent as-is and labelled unverified)"):
        manual = st.text_area("Tables, columns, keys", key="hc_manual_meta", height=110)
    if manual.strip():
        ctx = MetadataContext(ctx.source, ctx.target, ctx.lineage, ctx.origin, ctx.retrieved_at,
                              manual_text=manual, truncated=ctx.truncated)
    return ctx


def _show_report(report, response_text: str) -> None:
    st.markdown(f'<div class="banner"><b>{html.escape(LABEL)}</b><br>{html.escape(report.origin_text)}</div>',
                unsafe_allow_html=True)
    status_fn = {STATUS_VALID: st.success, STATUS_WARNINGS: st.warning,
                 STATUS_INVALID: st.error, STATUS_MISSING: st.error}[report.status]
    status_fn(f"Validation: {report.status}  |  sections found: {len(report.sections)}/4  |  "
              f"SQL blocks: {len(report.sql_blocks)}  |  table: {'yes' if report.has_table else 'no'}")
    for i in report.issues:
        if i.level == "error":
            st.error(i.message)
        elif i.level == "warning":
            st.warning(i.message)
        else:
            st.caption(i.message)
    for b in report.sql_blocks:
        verdict = ("valid single SELECT (read-only)" if b.select_only else
                   f"syntax valid, {b.statement_count} statement(s), category {b.category}" if b.syntax_valid
                   else "SYNTAX INVALID")
        with st.expander(f"SQL block {b.index}: {verdict}. NOT EXECUTED", expanded=not b.syntax_valid):
            st.code(b.sql, language="sql")
            for e in b.errors:
                st.caption(e)
    rendered, raw = st.tabs(["Rendered Markdown", "Raw text"])
    rendered.markdown(response_text)
    raw.code(response_text, language="markdown")


def _history_tab(svc) -> None:
    hc = svc["handoff"]
    history = hc.history()
    if not history:
        st.info("No handoffs yet. Generate a prompt on the 'New handoff' tab.")
        return
    st.dataframe(pd.DataFrame([{
        "Created (UTC)": m.get("created_at", ""), "Handoff id": m["handoff_id"], "Workflow": m.get("workflow"),
        "Status": m.get("status"), "Validation": m.get("validation_status"),
        "Origin confirmed": m.get("origin_confirmed"), "SQL blocks": m.get("sql_blocks"),
        "Saved at": m.get("saved_at"), "Snowflake copy": m.get("remote_status", "NOT_REQUESTED"),
        "Tables": ", ".join(m.get("metadata_tables", []))} for m in history]),
        width="stretch", hide_index=True)
    st.caption("History holds metadata only (ids, status, hashes, table names). Prompt and response text exist "
               "only for handoffs you saved.")
    saved = [m for m in history if m.get("status") == "SAVED"]
    if not saved:
        return
    pick = st.selectbox("Open a saved handoff", [m["handoff_id"] for m in saved])
    manifest = next(m for m in saved if m["handoff_id"] == pick)
    st.markdown(f'<div class="banner"><b>{html.escape(LABEL)}</b> | origin '
                f'{"confirmed by the user" if manifest.get("origin_confirmed") else "NOT confirmed"} | '
                f'validation {html.escape(str(manifest.get("validation_status")))}</div>', unsafe_allow_html=True)
    try:
        a, b, c = st.tabs(["Response", "Prompt", "SQL files"])
        a.markdown(svc["artifacts"].read_text(pick, "response.md"))
        b.code(svc["artifacts"].read_text(pick, "prompt.md"), language="markdown")
        for rel in [f for f in manifest.get("files", []) if f.startswith("sql/")]:
            c.caption(rel + " (NOT EXECUTED)")
            c.code(svc["artifacts"].read_text(pick, rel), language="sql")
    except ArtifactError as exc:
        st.error(str(exc))


def render(svc: dict) -> None:
    hc = svc["handoff"]
    st.markdown('<div class="hero"><h1>Claude Handoff Center</h1><p>Build a structured prompt, take it to '
                'Claude Enterprise yourself, paste the reply back, and validate it. No AI is called and nothing '
                'is executed automatically.</p></div>', unsafe_allow_html=True)
    st.markdown('<div class="banner"><b>AI MODE: MANUAL HANDOFF.</b> There is no API connection to Claude. '
                'A pasted response is only "manually provided"; it counts as Claude output only if you confirm it.'
                '</div>', unsafe_allow_html=True)
    tab_new, tab_hist = st.tabs(["New handoff", "Handoff history"])
    with tab_hist:
        _history_tab(svc)
    with tab_new:
        st.subheader("1. Selected workflow")
        key = st.selectbox("Workflow", list(TEMPLATES), key="hc_workflow",
                           format_func=lambda k: f"{TEMPLATES[k].title}  ({k})")
        if st.session_state.get("hc_last_workflow") != key:
            _clear_state()
            st.session_state["hc_last_workflow"] = key
        tpl = TEMPLATES[key]
        st.caption(tpl.description)

        st.subheader("2. User requirement")
        inputs = _collect_inputs(tpl, svc["files"])
        with st.expander("Business context (editable; included in the prompt)"):
            context = st.text_area("Business context", value=DEFAULT_BUSINESS_CONTEXT, key="hc_context",
                                   height=120)

        st.subheader("3. Relevant Snowflake metadata")
        metadata = _metadata_section(tpl)

        st.subheader("4. Generated Claude prompt")
        if st.button("Generate prompt", type="primary"):
            _clear_state()
            try:
                st.session_state["hc_prompt"] = hc.create_prompt(key, inputs, metadata, context)
            except PromptError as exc:
                st.error(str(exc))
            except ArtifactError as exc:
                st.error(f"Could not record the handoff: {exc}")
        prompt = st.session_state.get("hc_prompt")
        if prompt is None:
            st.info("Fill in the requirement and press Generate prompt.")
            return
        st.success(f"Prompt ready. Handoff id: {prompt.handoff_id} | {len(prompt.text):,} characters | "
                   f"metadata: {prompt.metadata_origin}")
        for w in prompt.warnings:
            st.warning(w)
        st.code(prompt.text, language="markdown")

        st.subheader("5. Copy Prompt")
        c1, c2 = st.columns([1, 1])
        with c1:
            copy_button(prompt.text)
        c2.download_button("Download prompt (.md)", prompt.text, file_name=f"{prompt.handoff_id}_prompt.md",
                           mime="text/markdown")

        st.subheader("6. Open Claude Enterprise")
        with st.expander("Instructions", expanded=True):
            st.markdown(INSTRUCTIONS)

        st.subheader("7. Paste the response")
        response_text = st.text_area("Claude's reply (paste the complete text)", key="hc_response", height=260)
        origin = st.checkbox("I confirm this text was produced by Claude Enterprise in response to this prompt",
                             key="hc_origin")

        st.subheader("8. Validate Response")
        if st.button("Validate Response"):
            st.session_state["hc_report"] = hc.submit_and_validate(prompt, response_text, origin)
            st.session_state["hc_validated_text"] = response_text
            st.session_state.pop("hc_saved", None)
        report = st.session_state.get("hc_report")
        validated_text = st.session_state.get("hc_validated_text", "")
        if report is not None and report.handoff_id == prompt.handoff_id:
            if response_text != validated_text:
                st.warning("The pasted text changed after validation. Press Validate Response again.")
            elif report.status != STATUS_MISSING:
                _show_report(report, validated_text)

            st.subheader("9. Save Result")
            current = (response_text == validated_text and report.status != STATUS_MISSING
                       and not report.has_secret_issue)
            override = False
            if report.errors and not report.has_secret_issue:
                override = st.checkbox("Save anyway although validation reported errors (recorded in history)")
            can_save = current and (not report.errors or override)
            if report.has_secret_issue:
                st.error("This response contains credential-like text and cannot be saved. Remove it and "
                         "validate again.")
            also_remote = False
            if hc.remote_available:
                also_remote = st.checkbox(
                    f"Also save a copy in Snowflake ({hc.remote_target})", key="hc_also_remote",
                    value=svc["settings"].save_to_snowflake,
                    help="The local copy is always saved first. Needs the table from "
                         "`python scripts/setup_snowflake.py --step 05 --execute`.")
            else:
                st.caption("Snowflake copy unavailable: Snowflake is not configured. Saving locally only.")
            if st.button("Save Result", disabled=not can_save):
                try:
                    saved = hc.save_result(prompt, validated_text, report, accepted_with_errors=override,
                                           also_remote=also_remote)
                    st.session_state["hc_saved"] = saved
                except ArtifactError as exc:
                    st.error(str(exc))
            saved = st.session_state.get("hc_saved")
            if saved is not None and saved.handoff_id == prompt.handoff_id:
                st.success(f"Saved {len(saved.files)} file(s) to outputs/handoffs/{saved.handoff_id}/ : "
                           + ", ".join(saved.files))
                st.caption("Saved SQL files are marked NOT EXECUTED. Review them before running anything.")
                r = saved.remote
                if r is not None and r.ok:
                    st.success(f"Also saved in Snowflake: {r.target} (handoff id {saved.handoff_id}).")
                elif r is not None:
                    st.error(f"Local copy saved, but the Snowflake copy FAILED ({r.error_category}): {r.message}")
