"""Data Quality and RCA workspace (Streamlit). SELECT-only; no data is modified; manual Claude handoff."""
from __future__ import annotations

import html

import pandas as pd
import streamlit as st

from copilot.services.dq_engine import (
    ACCEPTED_VALUES, DATE_VALIDITY, MIN_MAX, NOT_NULL, REF_INTEGRITY, ROW_COUNT, RULE_TYPES, SRC_TGT, UNIQUE, DqRule, DqStore, build_sql,
    suggest_rules, validate_rule,
)
from copilot.services.rca_engine import CONFIRMED, DISCLAIMER, POTENTIAL, REJECTED
from copilot.services.response_validator import LABEL
from copilot.services.safe_sql import SQLValidationError
from copilot.services.snowflake_service import SnowflakeServiceError
from copilot.ui.handoff_center import INSTRUCTIONS, copy_button

SK = "dq_"
ICON = {"PASS": "🟩", "FAIL": "🟥", "ERROR": "🟧", "SKIPPED": "⬜"}


def _ss(key, default):
    return st.session_state.setdefault(SK + key, default)


def _tab_rules(svc) -> None:
    s, cfg = svc["dq"], svc["settings"].snowflake
    ok = svc["snowflake"].is_configured
    st.markdown("#### 1. Choose a table and columns")
    if not ok:
        st.warning("Snowflake is not configured: tables cannot be listed and rules cannot run. Rules can still be defined.")
    db = st.text_input("Database", value=cfg.database, key=SK + "db")
    if st.button("List tables", disabled=not (ok and db.strip())):
        try:
            st.session_state[SK + "browse"] = s.tables(db.strip())
        except SnowflakeServiceError as exc:
            st.error(exc.message)
    schemas, tables = st.session_state.get(SK + "browse", ([], []))
    table = None
    if tables:
        label = st.selectbox("Table", [f"{a}.{b} ({c})" for a, b, c in tables], key=SK + "tbl")
        table = next((a, b) for a, b, c in tables if f"{a}.{b} ({c})" == label)
        if st.button("Load columns"):
            sts, bad = s.structures([(db.strip(), table[0], table[1])])
            st.session_state[SK + "struct"] = sts[0] if sts else None
            for _, cat, msg in bad:
                st.error(f"{cat}: {msg}")
    stc = st.session_state.get(SK + "struct")
    rules = _ss("rules", [])
    if stc is not None:
        st.dataframe(pd.DataFrame([{"Column": c.name, "Type": c.display_type, "Nullable": c.nullable, "Key": c.name.upper() in {k.upper() for k in stc.primary_key}}
                                   for c in stc.columns]), width="stretch", hide_index=True)
        if st.button("Suggest rules from metadata (NOT NULL columns, primary key)"):
            have = {r.rule_id for r in rules}
            rules += [r for r in suggest_rules(stc) if r.rule_id not in have]
    st.markdown("#### 2. Configure a rule")
    qn = f"{stc.database}.{stc.schema}.{stc.name}" if stc is not None else st.text_input("Table (SCHEMA.TABLE or DB.SCHEMA.TABLE)", key=SK + "qn")
    cols = [c.name for c in stc.columns] if stc is not None else []
    rtype = st.selectbox("Rule type", RULE_TYPES, key=SK + "rt")
    col = ""
    if rtype != ROW_COUNT and rtype != SRC_TGT:
        col = ",".join(st.multiselect("Column(s)", cols, key=SK + "col", max_selections=None if rtype == UNIQUE else 1)) if cols else \
            st.text_input("Column(s)", key=SK + "colt")
    p: dict = {}
    if rtype == ACCEPTED_VALUES:
        p["values"] = [v.strip() for v in st.text_area("Accepted values (one per line)", key=SK + "vals").splitlines() if v.strip()]
    elif rtype == MIN_MAX:
        a, b = st.columns(2)
        p["min"], p["max"] = a.text_input("Minimum", key=SK + "mn"), b.text_input("Maximum", key=SK + "mx")
    elif rtype == DATE_VALIDITY:
        a, b, c = st.columns(3)
        p["min_date"], p["max_date"], p["date_format"] = a.text_input("Earliest (YYYY-MM-DD)", key=SK + "d1"), b.text_input("Latest (YYYY-MM-DD)", key=SK + "d2"), \
            c.text_input("Text format (optional)", key=SK + "df")
        p["allow_future"] = st.checkbox("Allow future dates", value=True, key=SK + "fut")
    elif rtype == REF_INTEGRITY:
        p["ref_table"], p["ref_column"] = st.text_input("Parent table", key=SK + "rtb"), st.text_input("Parent column", key=SK + "rcl")
    elif rtype in (ROW_COUNT, SRC_TGT):
        p["source_table"] = st.text_input("Source table", key=SK + "stb")
        if rtype == SRC_TGT:
            p["key_columns"] = [x.strip() for x in st.text_input("Key columns (SRC:TGT, comma separated)", key=SK + "kc").split(",") if x.strip()]
            p["compare_columns"] = [x.strip() for x in st.text_input("Compare columns (SRC:TGT, comma separated)", key=SK + "cc").split(",") if x.strip()]
    p["max_failure_pct"] = st.number_input("Allowed failure % (0 = none)", 0.0, 100.0, 0.0, key=SK + "tol")
    rid = st.text_input("Rule id", value=f"R{len(rules) + 1:03d}", key=SK + "rid")
    new = DqRule(rid.strip(), rtype, qn.strip(), col, {k: v for k, v in p.items() if v not in ("", None)} | {"max_failure_pct": p["max_failure_pct"]})
    problems = validate_rule(new, [stc] if stc is not None else [])
    for pr in problems:
        st.warning(pr)
    if st.button("Add rule", disabled=bool(problems) or any(r.rule_id == new.rule_id for r in rules)):
        rules.append(new)
        st.rerun()
    st.markdown(f"#### 3. Configured rules ({len(rules)})")
    if rules:
        st.dataframe(pd.DataFrame([{"Rule": r.rule_id, "Type": r.rule_type, "Table": r.table, "Column": r.column, "Parameters": str(r.params)} for r in rules]),
                     width="stretch", hide_index=True)
        rm = st.selectbox("Remove a rule", [""] + [r.rule_id for r in rules], key=SK + "rm")
        if rm and st.button("Remove"):
            rules[:] = [r for r in rules if r.rule_id != rm]
            st.rerun()


def _tab_run(svc) -> None:
    s, cfg = svc["dq"], svc["settings"]
    rules = _ss("rules", [])
    if not rules:
        st.info("Add rules in step 1 first.")
        return
    st.caption("Each rule becomes one read-only SELECT. Review them below, approve, and run. Results are what Snowflake returns.")
    stc = [st.session_state[SK + "struct"]] if st.session_state.get(SK + "struct") is not None else []
    for r in rules:
        with st.expander(f"{r.rule_id}: {r.rule_type} on {r.table}.{r.column}"):
            bad = validate_rule(r, stc)
            if bad:
                st.error(" ".join(bad))
            else:
                st.code(build_sql(r, stc).count_sql, language="sql")
    ok = st.checkbox("I reviewed the generated queries and approve running them read-only", key=SK + "ok")
    if st.button("Run DQ checks", type="primary", disabled=not (ok and svc["snowflake"].is_configured)):
        with st.spinner("Running..."):
            sts, bad = s.structures_for_rules(rules, cfg.snowflake.database) if svc["snowflake"].is_configured else ([], [])
            st.session_state[SK + "structs"] = sts + stc
            st.session_state[SK + "run"] = s.engine.run(rules, sts + stc)
            for k in ("samples", "evidence", "analysis", "decisions", "prompt", "reply"):
                st.session_state.pop(SK + k, None)
        for n, cat, msg in bad:
            st.warning(f"Metadata for {n} not loaded ({cat}): {msg}")
    run = st.session_state.get(SK + "run")
    if run is None:
        return
    c = st.columns(4)
    for col, name in zip(c, ("PASS", "FAIL", "ERROR", "SKIPPED")):
        col.metric(name, sum(1 for r in run.results if r.status == name))
    st.dataframe(pd.DataFrame([{"": ICON[r.status], **r.row()} for r in run.results]), width="stretch", hide_index=True)
    st.caption(f"Run {run.run_id} stored in outputs/dq_results/. {run.tolerance_note} Errors are shown as errors, never as passes.")


def _tab_rca(svc) -> None:
    s = svc["dq"]
    run = st.session_state.get(SK + "run")
    if run is None or not run.failed:
        st.info("Run the DQ checks first. RCA analyses FAILED rules only." if run is None else "No rule failed, so there is nothing to analyse.")
        return
    rules, sts = st.session_state[SK + "rules"], st.session_state.get(SK + "structs", [])
    st.info(DISCLAIMER)
    req = st.text_area("Business requirement", key=SK + "req", height=70)
    c1, c2 = st.columns(2)
    src, tgt = c1.text_input("Source table", key=SK + "src"), c2.text_input("Target table", key=SK + "tgt")
    sql = st.text_area("Transformation SQL (optional, enables transformation / join / NULL-handling causes)", key=SK + "sql", height=140)
    logs = st.text_area("Other observed evidence: logs, query results (optional; redacted before use)", key=SK + "logs", height=70)
    inc = st.checkbox("Collect sample failing rows from Snowflake (real data; may contain personal data)", value=True, key=SK + "inc")
    if st.button("Collect evidence and derive candidates", type="primary", disabled=not svc["snowflake"].is_configured):
        with st.spinner("Running read-only evidence queries..."):
            _, mapping, _ = s.analyze(run, rules, sts, sql)
            samples, evidence = s.collect(run, rules, sts, inc, 10, mapping)
            analysis, _, _ = s.analyze(run, rules, sts, sql, samples, evidence)
        st.session_state.update({SK + "samples": samples, SK + "evidence": evidence, SK + "analysis": analysis})
        st.session_state.pop(SK + "decisions", None)
    a = st.session_state.get(SK + "analysis")
    if a is None:
        return
    st.markdown("##### Observed evidence")
    st.dataframe(pd.DataFrame([{"ID": e.eid, "Source": e.source, "Evidence": e.text} for e in a.observed]), width="stretch", hide_index=True)
    st.markdown("##### Potential causes (hypotheses, not confirmed)")
    dec = _ss("decisions", {})
    for cand in a.candidates:
        st_, note = dec.get(cand.cid, (POTENTIAL, ""))
        with st.expander(f"{cand.cid} [{cand.category}] {cand.title} - {cand.matched} of {cand.total} checks matched - {st_}"):
            st.write(cand.explanation)
            for t in cand.evidence_for:
                st.markdown(f"- ✅ observed: {html.escape(t)}")
            for t in cand.evidence_against:
                st.markdown(f"- ❌ against: {html.escape(t)}")
            for t in cand.missing:
                st.markdown(f"- ❔ not yet checked: {html.escape(t)}")
            for q in cand.validation_sql:
                st.code(q, language="sql")
            ns = st.selectbox("Reviewer decision (yours, not the app's)", [POTENTIAL, CONFIRMED, REJECTED], index=[POTENTIAL, CONFIRMED, REJECTED].index(st_), key=f"{SK}d_{cand.cid}")
            nt = st.text_input("Evidence / note (required to confirm)", value=note, key=f"{SK}n_{cand.cid}")
            dec[cand.cid] = (ns if (ns != CONFIRMED or nt.strip()) else POTENTIAL, nt)
            if ns == CONFIRMED and not nt.strip():
                st.warning("A cause stays POTENTIAL until you record the evidence that confirms it.")
    st.markdown("##### Missing evidence")
    st.write(a.missing or ["None listed."])
    st.markdown("#### Claude handoff (manual)")
    incl = st.checkbox("Include redacted sample rows in the prompt", key=SK + "incp")
    if st.button("Generate RCA prompt"):
        try:
            st.session_state[SK + "prompt"] = s.create_prompt(req, src, tgt, run, a, sts, sql, st.session_state.get(SK + "samples"), incl, logs)
        except Exception as exc:  # noqa: BLE001
            st.error(getattr(exc, "message", str(exc)))
    p = st.session_state.get(SK + "prompt")
    if p is not None:
        st.code(p.text, language="markdown")
        copy_button(p.text)
        with st.expander("How to use Claude Enterprise"):
            st.markdown(INSTRUCTIONS)
        text = st.text_area("Paste Claude's reply", key=SK + "paste", height=200)
        origin = st.checkbox("I confirm this text was produced by Claude Enterprise for this prompt", key=SK + "origin")
        if st.button("Validate reply"):
            base, warns = s.check_reply(p, text, origin)
            st.session_state[SK + "reply"] = (base, warns, text)
        r = st.session_state.get(SK + "reply")
        if r:
            st.markdown(f'<div class="banner"><b>{html.escape(LABEL)}</b></div>', unsafe_allow_html=True)
            (st.success if r[0].status == "VALID" else st.warning)(f"Validation: {r[0].status}")
            for w in r[1]:
                st.warning(w)


def _tab_report(svc) -> None:
    s, cfg = svc["dq"], svc["settings"]
    run, a = st.session_state.get(SK + "run"), st.session_state.get(SK + "analysis")
    if run is None:
        st.info("Run the DQ checks first.")
        return
    from copilot.services.rca_engine import RcaAnalysis
    reply = st.session_state.get(SK + "reply")
    include = st.checkbox("Include sample rows in the report (real data)", key=SK + "rep_s")
    files = s.exports(run, a or RcaAnalysis(), st.session_state.get(SK + "decisions"), st.session_state.get(SK + "samples") if include else None,
                      reply[2] if reply and reply[0].status != "MISSING" else None, st.session_state.get(SK + "req", ""))
    a1, b1, c1 = st.columns(3)
    a1.download_button("Markdown report", files["md"], file_name="dq_rca_report.md", mime="text/markdown", type="primary")
    b1.download_button("CSV results", files["csv"], file_name="dq_results.csv", mime="text/csv")
    c1.download_button("Excel report", files["xlsx"], file_name="dq_rca_report.xlsx", mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    if st.button("Also save under outputs/rca_reports/"):
        st.success("Saved: " + ", ".join(str(p) for p in s.save_exports(files, cfg.outputs_dir, run.run_id)))
    with st.expander("Preview"):
        st.markdown(files["md"])


def _tab_history(svc) -> None:
    store = DqStore(svc["settings"].outputs_dir)
    ids = store.list_runs()
    st.markdown("#### Stored DQ runs (rule definitions and counts only)")
    pick = st.selectbox("Run", [""] + ids, key=SK + "hist")
    if pick:
        r = store.load(pick)
        st.dataframe(pd.DataFrame([x.row() for x in r.results]), width="stretch", hide_index=True)


def render(svc: dict) -> None:
    st.markdown('<div class="hero"><h1>Data Quality and Root Cause Analysis</h1><p>Define rules, run read-only checks on Snowflake, collect '
                'evidence, derive deterministic root-cause candidates and report. Potential causes are never presented as confirmed.</p></div>', unsafe_allow_html=True)
    st.markdown('<div class="banner"><b>AI MODE: MANUAL HANDOFF.</b> No API call. Only SELECT statements run; no data is modified.</div>', unsafe_allow_html=True)
    tabs = st.tabs(["1 · Rules", "2 · Run", "3 · RCA", "4 · Report", "History"])
    for t, fn in zip(tabs, (_tab_rules, _tab_run, _tab_rca, _tab_report, _tab_history)):
        with t:
            fn(svc)
