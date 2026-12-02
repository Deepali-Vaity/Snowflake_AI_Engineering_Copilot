"""SQL Optimizer workspace (Streamlit). Manual Claude handoff; only approved single SELECTs ever run.

Nothing on this page invents a performance figure: numbers come from Snowflake (EXPLAIN, query history) or are absent.
"""
from __future__ import annotations

import html

import pandas as pd
import streamlit as st

from copilot.services.artifact_service import ArtifactError
from copilot.services.file_service import ALLOWED_EXTENSIONS, FileServiceError
from copilot.services.optimization_report import ReportData, build_report
from copilot.services.prompt_service import PromptError
from copilot.services.response_validator import LABEL, STATUS_INVALID, STATUS_MISSING, STATUS_VALID, STATUS_WARNINGS
from copilot.services.snowflake_service import SnowflakeServiceError
from copilot.services.sql_developer_service import ExecutionRefused
from copilot.services.sql_structure import PERF_DISCLAIMER
from copilot.ui import sql_review
from copilot.ui.handoff_center import INSTRUCTIONS, copy_button
from copilot.ui.sql_developer import _execute_select
from copilot.utils.helpers import utc_now_iso

SK = "sqlo_"
LEVEL_FN = {"error": st.error, "warning": st.warning, "info": st.info}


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


def _plan_view(title: str, plan) -> None:
    if plan is None:
        return
    if not plan.ok:
        st.error(f"{title}: EXPLAIN failed ({plan.error_category}): {plan.message}")
        return
    st.markdown(f"**{title}**")
    st.caption("Figures are Snowflake's compile-time plan ESTIMATES. The query was not run; this is not measured performance.")
    g = plan.global_stats
    c = st.columns(3)
    c[0].metric("partitionsTotal", g.get("partitionsTotal", "n/a"))
    c[1].metric("partitionsAssigned", g.get("partitionsAssigned", "n/a"))
    c[2].metric("bytesAssigned", f"{g['bytesAssigned']:,}" if isinstance(g.get("bytesAssigned"), int) else "n/a")
    if plan.scans:
        st.dataframe(pd.DataFrame([{"Table": r.get("objects"), "Alias": r.get("alias"), "Columns": r.get("expressions"),
                                    "partitionsAssigned": r.get("partitionsAssigned"), "partitionsTotal": r.get("partitionsTotal"),
                                    "bytesAssigned": r.get("bytesAssigned")} for r in plan.scans]),
                     width="stretch", hide_index=True)
    with st.expander("Full plan rows"):
        st.dataframe(pd.DataFrame(list(plan.rows)), width="stretch", hide_index=True)


# ---------------------------------------------------------------------------- tab 1
def _tab_analyze(svc) -> None:
    opt, files, cfg = svc["sqloptimizer"], svc["files"], svc["settings"].snowflake
    configured = svc["snowflake"].is_configured
    st.markdown("#### SQL to optimize")
    sql = st.text_area("SQL (one statement) *", key=f"{SK}sql", height=220,
                       placeholder="Paste the SELECT you want to analyze and optimize.")
    sql = _upload(files, f"{SK}sql_file", sql)
    explain = st.checkbox("Also run Snowflake EXPLAIN on the original (compiles only; the query is not run)",
                          key=f"{SK}explain_opt", disabled=not configured)
    if not configured:
        st.warning("Snowflake is not configured: structure analysis works, but table metadata and EXPLAIN are unavailable.")
    if st.button("Analyze", type="primary", disabled=not sql.strip()):
        with st.spinner("Parsing, formatting and reading table metadata..."):
            if configured:
                ctx = opt.prepare(sql, cfg.database, cfg.schema, run_explain=explain)
            else:
                from copilot.services.sql_developer_service import StructureLoad
                from copilot.services.sql_optimizer_service import OptimizationContext
                from copilot.services.sql_review_service import ReviewContext
                from copilot.services.sql_structure import analyze_structure, format_sql
                load = StructureLoad(loaded_at=utc_now_iso())
                rctx = ReviewContext(sql, load, svc["sqldev"].analyze(sql, load), None, [], utc_now_iso())
                ctx = OptimizationContext(sql, analyze_structure(sql), format_sql(sql), rctx, None, utc_now_iso())
        st.session_state[f"{SK}ctx"] = ctx
        _clear("prompt", "reply", "pasted", "optimized", "cmp", "cmp_rows", "meas", "origin_ok")
    ctx = st.session_state.get(f"{SK}ctx")
    if ctx is None:
        st.info("Paste a SELECT and press Analyze. The structure is derived from the SQLGlot syntax tree.")
        return
    s = ctx.structure
    if not s.parse_ok:
        st.error(f"The SQL could not be analyzed: {s.error}")
        return
    st.info(PERF_DISCLAIMER)
    m = st.columns(5)
    m[0].metric("Complexity index", f"{s.complexity_score}", s.complexity_label, delta_color="off",
                help="Weighted count of query features. A description of the SQL text, NOT a runtime prediction.")
    m[1].metric("Tables", s.metrics.get("tables", 0))
    m[2].metric("Joins", s.metrics.get("joins", 0))
    m[3].metric("Subqueries", s.metrics.get("subqueries", 0))
    m[4].metric("Window functions", s.metrics.get("window_functions", 0))
    for name, cat, msg in ctx.review.load.extra_errors:
        st.error(f"Could not load metadata for {name} ({cat}): {msg}")
    if ctx.plan is not None:
        _plan_view("EXPLAIN plan of the original", ctx.plan)
    elif configured and st.button("Run EXPLAIN on the original now"):
        with st.spinner("Asking Snowflake to compile the query..."):
            opt.explain(ctx)
        st.rerun()

    st.markdown("##### Findings from the syntax tree (heuristic; may miss issues or over-report)")
    if s.findings:
        order = {"error": 0, "warning": 1, "info": 2}
        st.dataframe(pd.DataFrame([{"Level": f.level.upper(), "Check": f.check, "Finding": f.message}
                                   for f in sorted(s.findings, key=lambda f: order[f.level])]),
                     width="stretch", hide_index=True)
    else:
        st.success("No structural findings. That does not mean the query is optimal.")
    cols = st.columns(2)
    with cols[0]:
        st.markdown("**Joins**")
        st.dataframe(pd.DataFrame([{"Kind": j.kind, "Table": j.table, "Condition": j.condition or "(none)", "Linked": j.linked}
                                   for j in s.joins]) if s.joins else pd.DataFrame({"": ["none"]}),
                     width="stretch", hide_index=True)
        st.markdown("**Aggregations**")
        st.write(list(s.aggregates) or "none")
    with cols[1]:
        st.markdown("**Subqueries**")
        st.dataframe(pd.DataFrame([{"Kind": q.kind, "Depth": q.depth, "Correlated": q.correlated} for q in s.subqueries])
                     if s.subqueries else pd.DataFrame({"": ["none"]}), width="stretch", hide_index=True)
        st.markdown("**Window functions**")
        st.write([w.text for w in s.windows] or "none")
    if s.repeated:
        st.markdown("**Repeated expressions**")
        st.write([f"{e} (x{n})" for e, n in s.repeated])
    f = ctx.formatted
    st.markdown("##### Formatted SQL")
    if f.ok:
        st.caption(f.note)
        st.code(f.text, language="sql")
        st.download_button("Download formatted SQL", f.text, file_name="formatted.sql", mime="text/plain",
                           on_click=svc["sqldev"].record_download, args=("formatted",))
    else:
        st.warning(f.note)


# ---------------------------------------------------------------------------- tab 2
def _tab_prompt(svc) -> None:
    opt, files = svc["sqloptimizer"], svc["files"]
    ctx = st.session_state.get(f"{SK}ctx")
    if ctx is None or not ctx.structure.parse_ok:
        st.info("Analyze a SQL statement in step 1 first.")
        return
    st.markdown("#### Optimization prompt")
    st.caption("The prompt contains the original SQL, the structure derived from the syntax tree, the real table metadata, "
               "the Snowflake EXPLAIN output (if collected) and your business constraints.")
    goal = st.text_area("Optimization goal *", key=f"{SK}goal", height=80, value="Reduce the data scanned and the work done "
                        "without changing the result.")
    constraints = st.text_area("Business constraints (must stay true)", key=f"{SK}constraints", height=100,
                               placeholder="e.g. Output columns and their order must not change. No new objects. Results must match exactly.")
    symptoms = st.text_area("Observed symptoms (optional; facts only)", key=f"{SK}symptoms", height=80,
                            placeholder="e.g. Takes several minutes on the large table. Query profile shows a large join.")
    measured = st.text_area("Measured evidence you already have (optional)", key=f"{SK}measured_in", height=80,
                            help="Figures pasted here are the only figures the reply may quote.")
    measured = _upload(files, f"{SK}ev_file", measured)
    if ctx.plan is None or not ctx.plan.ok:
        st.caption("No EXPLAIN output is available; the prompt will say so and will not contain plan figures.")
    if st.button("Generate optimization prompt", type="primary", disabled=ctx.review.analysis.statement_count != 1 or not goal.strip()):
        try:
            st.session_state[f"{SK}prompt"] = opt.create_prompt(ctx, goal, constraints, symptoms, measured)
            _clear("reply", "pasted", "optimized", "cmp", "cmp_rows", "meas")
        except (PromptError, ArtifactError) as exc:
            st.error(str(exc))
    prompt = st.session_state.get(f"{SK}prompt")
    if prompt is None:
        return
    st.success(f"Prompt ready. Handoff id {prompt.handoff_id} | {len(prompt.text):,} characters | "
               f"parts supplied: {', '.join(sorted(prompt.supplied_inputs))}")
    for w in prompt.warnings:
        st.warning(w)
    st.code(prompt.text, language="markdown")
    a, b = st.columns(2)
    with a:
        copy_button(prompt.text)
    b.download_button("Download prompt (.md)", prompt.text, file_name=f"{prompt.handoff_id}_optimization_prompt.md",
                      mime="text/markdown", on_click=svc["sqldev"].record_download, args=("optimizer_prompt",))
    with st.expander("How to use Claude Enterprise (manual handoff)", expanded=True):
        st.markdown(INSTRUCTIONS)


# ---------------------------------------------------------------------------- tab 3
def _tab_optimized(svc) -> None:
    opt = svc["sqloptimizer"]
    ctx, prompt = st.session_state.get(f"{SK}ctx"), st.session_state.get(f"{SK}prompt")
    if ctx is None:
        st.info("Analyze a SQL statement in step 1 first.")
        return
    mode = st.radio("How do you provide the optimized SQL?",
                    ["Paste Claude's complete reply (validated)", "Enter optimized SQL myself (no reply validation)"],
                    key=f"{SK}mode", horizontal=True)
    optimized, reply, origin = "", None, False
    if mode.startswith("Paste"):
        if prompt is None:
            st.info("Generate the optimization prompt in step 2 first.")
            return
        text = st.text_area("Paste Claude's complete reply", key=f"{SK}paste", height=260)
        origin = st.checkbox("I confirm this text was produced by Claude Enterprise in response to this prompt", key=f"{SK}origin")
        if st.button("Validate reply", type="primary"):
            st.session_state[f"{SK}reply"] = opt.check_reply(prompt, ctx, text, origin)
            st.session_state[f"{SK}pasted"] = text
            st.session_state[f"{SK}origin_ok"] = origin
            _clear("optimized", "cmp", "cmp_rows", "meas")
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
        if reply.unsupported_performance_claims:
            st.error("These statements give performance figures that are NOT in the evidence you supplied. They are not "
                     "measurements:\n\n" + "\n".join(f'- "{c}"' for c in reply.unsupported_performance_claims))
        if reply.execution_claims:
            st.warning("Statements that sound like SQL was run or validated (Claude cannot run SQL): "
                       + " | ".join(f'"{c}"' for c in reply.execution_claims))
        if reply.confirmations:
            with st.container(border=True):
                st.markdown("##### Human confirmation required")
                for c in reply.confirmations:
                    st.markdown(f"- {esc(c)}")
        issues = [i for i in reply.all_issues if i.code != "not_executed"]
        if issues:
            order = {"error": 0, "warning": 1, "info": 2}
            with st.expander(f"Validation checks ({len(issues)})", expanded=bool(reply.errors or reply.warnings)):
                st.dataframe(pd.DataFrame([{"Level": i.level.upper(), "Check": i.code, "Finding": i.message}
                                           for i in sorted(issues, key=lambda i: order[i.level])]),
                             width="stretch", hide_index=True)
        for name, body in reply.sections.items():
            with st.expander(name, expanded=name in ("Findings", "Change log")):
                st.markdown(body)
        cands = list(reply.candidates)
        if len(cands) > 1 or not reply.optimized_sql:
            idx = st.selectbox("Which SQL block is the optimized query?", range(len(cands)),
                               format_func=lambda i: f"Block {i + 1}: {' '.join(cands[i].split())[:80]}", key=f"{SK}cand") if cands else None
            optimized = cands[idx] if idx is not None else ""
        else:
            optimized = reply.optimized_sql
    else:
        optimized = st.text_area("Optimized SQL (one SELECT)", key=f"{SK}own", height=220)
    st.session_state[f"{SK}optimized"] = optimized.strip()
    if not optimized.strip():
        return

    st.markdown("#### Optimized SQL")
    st.code(optimized, language="sql")
    run_plan = st.checkbox("Also run EXPLAIN on the optimized SQL (compiles only)", key=f"{SK}plan_after",
                           disabled=not svc["snowflake"].is_configured)
    if st.button("Compare with the original", type="primary"):
        with st.spinner("Comparing..."):
            st.session_state[f"{SK}cmp"] = opt.compare(ctx, optimized, run_plan)
        st.session_state.pop(f"{SK}meas", None)
    cmpn = st.session_state.get(f"{SK}cmp")
    if cmpn is None:
        return
    if cmpn.optimized_sql.strip() != optimized.strip():
        st.warning("The optimized SQL changed after the comparison. Press 'Compare with the original' again.")
    st.info(PERF_DISCLAIMER)
    if not cmpn.logic.comparable:
        st.error(f"Logic comparison not possible: {cmpn.logic.error}")
    else:
        (st.warning if cmpn.logic.result_affecting else st.success)(cmpn.logic.summary)
        st.caption(cmpn.logic.note)
        for g, changes in cmpn.groups.items():
            with st.expander(f"Changed {g.lower()} ({len(changes)})", expanded=True):
                for c in changes:
                    st.markdown(f"- {esc(c.text)}" + ("" if c.affects_results else " _(presentation only)_"))
        if not cmpn.groups:
            st.success("No changed filters, joins or aggregations were detected.")
    st.markdown("##### Structure before / after")
    st.dataframe(pd.DataFrame([{"Metric": r.name, "Before": r.before, "After": r.after, "Change": r.delta} for r in cmpn.metrics]),
                 width="stretch", hide_index=True)
    st.caption("Fewer nodes or joins do not imply a faster query.")
    st.markdown("##### Validation of the optimized SQL by this application's static checks")
    a, b, c = st.columns(3)
    a.metric("Errors", len(cmpn.analysis_after.errors))
    b.metric("Findings resolved", len(cmpn.resolved) + len(cmpn.structural_resolved))
    c.metric("New warnings/errors", len(cmpn.introduced) + len(cmpn.structural_introduced), delta_color="inverse")
    for f in list(cmpn.introduced) + list(cmpn.structural_introduced):
        st.warning(f"Introduced by the optimization: [{f.level}] {f.check}: {f.message}")
    if cmpn.plan_after is not None:
        _plan_view("EXPLAIN plan of the optimized SQL", cmpn.plan_after)
    if cmpn.plan_delta:
        st.markdown("**EXPLAIN estimate comparison** (plan estimates, not execution)")
        st.dataframe(pd.DataFrame([{"Figure": k, "Original": v[0], "Optimized": v[1]} for k, v in cmpn.plan_delta.items()]),
                     width="stretch", hide_index=True)


# ---------------------------------------------------------------------------- tab 4
def _tab_verify(svc) -> None:
    opt, rev, sd = svc["sqloptimizer"], svc["sqlreview"], svc["sqldev"]
    ctx, cmpn = st.session_state.get(f"{SK}ctx"), st.session_state.get(f"{SK}cmp")
    if ctx is None or cmpn is None:
        st.info("Compare the optimized SQL with the original in step 3 first.")
        return
    optimized = cmpn.optimized_sql
    orig_rep, new_rep = ctx.review.analysis, cmpn.analysis_after
    ok_both = orig_rep.statements and new_rep.statements and orig_rep.statements[0].executable and new_rep.statements[0].executable
    if not ok_both:
        st.warning("Both statements must be single read-only SELECTs to run them here. Anything else can only be downloaded.")
        return
    if not svc["snowflake"].is_configured:
        st.warning("Snowflake is not configured.")
        return
    errs = len(orig_rep.errors) + len(new_rep.errors)
    ack = st.checkbox(f"I understand the {errs} analysis error(s) and still want to run them", key=f"{SK}ack") if errs else False

    st.markdown("#### A. Compare real results (original vs optimized)")
    ok1 = st.checkbox("I have reviewed both statements and approve running BOTH, read-only", key=f"{SK}cmp_ok")
    if st.button("Run both and compare results", type="primary", disabled=not (ok1 and (ack or not errs))):
        try:
            with st.spinner("Running both queries..."):
                st.session_state[f"{SK}cmp_rows"] = rev.compare_results(ctx.sql, optimized, orig_rep, new_rep, ack)
            st.session_state.pop(f"{SK}cmp_err", None)
        except (ExecutionRefused, SnowflakeServiceError) as exc:
            st.session_state[f"{SK}cmp_err"] = getattr(exc, "message", str(exc))
    if st.session_state.get(f"{SK}cmp_err"):
        st.error(st.session_state[f"{SK}cmp_err"])
    rc = st.session_state.get(f"{SK}cmp_rows")
    if rc is not None:
        m = st.columns(3)
        m[0].metric("Original rows", f"{rc.rows_original:,}")
        m[1].metric("Optimized rows", f"{rc.rows_corrected:,}")
        m[2].metric("Result sets", {True: "IDENTICAL", False: "DIFFER", None: "INCONCLUSIVE"}[rc.identical])
        if rc.identical is None:
            st.warning(rc.inconclusive_reason)
        elif rc.identical:
            st.success("Same rows on the data as it is now (row order ignored). Evidence for today's data only, not proof of equivalence.")
        else:
            st.error("The queries return DIFFERENT results. The optimization changed the answer.")
            x, y = st.columns(2)
            x.markdown("Only in original (sample)"); x.write([list(r) for r in rc.only_in_original])
            y.markdown("Only in optimized (sample)"); y.write([list(r) for r in rc.only_in_corrected])

    st.markdown("#### B. Measure with Snowflake execution evidence")
    st.caption("Runs each query several times, alternating order, with the result cache disabled, then reads the figures "
               "Snowflake recorded in INFORMATION_SCHEMA query history. No ACCOUNT_USAGE access is needed. Each run uses warehouse "
               "credits. On small data, differences are usually noise.")
    runs = st.slider("Runs per query", 1, 5, 3, key=f"{SK}runs")
    ok2 = st.checkbox(f"I approve running each query {runs} time(s) (read-only, result cache off)", key=f"{SK}meas_ok")
    if st.button("Run measurement", disabled=not (ok2 and (ack or not errs))):
        try:
            with st.spinner("Running and reading query history..."):
                st.session_state[f"{SK}meas"] = opt.measure(ctx, optimized, orig_rep, new_rep, runs, ack)
            st.session_state.pop(f"{SK}meas_err", None)
        except (ExecutionRefused, SnowflakeServiceError) as exc:
            st.session_state[f"{SK}meas_err"] = getattr(exc, "message", str(exc))
    if st.session_state.get(f"{SK}meas_err"):
        st.error(st.session_state[f"{SK}meas_err"])
    ms = st.session_state.get(f"{SK}meas")
    if ms is not None:
        if not ms.history_ok:
            st.error(f"Query history could not be read: {ms.history_message}")
        rows = []
        for r in ms.records:
            p = ms.profiles.get(r.query_id)
            rows.append({"Query": r.label, "Run": r.run, "Query id": r.query_id, "Rows": r.rows,
                         "Total elapsed (ms)": None if p is None else p.total_elapsed_ms,
                         "Compilation (ms)": None if p is None else p.compilation_ms,
                         "Execution (ms)": None if p is None else p.execution_ms,
                         "Bytes scanned": None if p is None else p.bytes_scanned,
                         "Possibly cached": None if p is None else p.possibly_cached})
        st.dataframe(pd.DataFrame(rows), width="stretch", hide_index=True)
        (st.info if ms.profiles else st.warning)(ms.verdict)
        for n in ms.notes:
            st.caption(n)
        st.caption("Empty cells mean Snowflake did not report the figure. Partitions scanned and spill are not available "
                   "from this view and are not shown.")

    st.markdown("#### Run the optimized query and view its rows")
    _execute_select(svc, sd, 1, optimized, new_rep, prefix=f"{SK}x_")


# ---------------------------------------------------------------------------- tab 5
def _tab_report(svc) -> None:
    ctx, cmpn = st.session_state.get(f"{SK}ctx"), st.session_state.get(f"{SK}cmp")
    if ctx is None:
        st.info("Analyze a SQL statement in step 1 first.")
        return
    reply = st.session_state.get(f"{SK}reply") if st.session_state.get(f"{SK}mode", "").startswith("Paste") else None
    prompt = st.session_state.get(f"{SK}prompt")
    data = ReportData(ctx, utc_now_iso(), cmpn.optimized_sql if cmpn else "",
                      LABEL if reply is not None else ("USER-PROVIDED SQL" if cmpn else ""),
                      bool(st.session_state.get(f"{SK}origin_ok")) if reply is not None else False,
                      prompt.handoff_id if prompt is not None and reply is not None else "", reply, cmpn,
                      st.session_state.get(f"{SK}cmp_rows"), st.session_state.get(f"{SK}meas"))
    text = build_report(data)
    st.info(PERF_DISCLAIMER)
    st.caption("The report contains the SQL and any results you generated above. Review it before sharing; it is not sent anywhere.")
    st.download_button("Download optimization report (.md)", text, file_name="optimization_report.md", mime="text/markdown",
                       type="primary", on_click=svc["sqldev"].record_download, args=("optimizer_report",))
    with st.expander("Preview", expanded=True):
        st.markdown(text)


# ---------------------------------------------------------------------------- tab 7
def _tab_snowflake(svc) -> None:
    hist = svc["sqloptimizer"].history
    st.markdown("#### Recent queries run by this application (Snowflake query history)")
    st.caption("Read from INFORMATION_SCHEMA.QUERY_HISTORY for this session's role. ACCOUNT_USAGE is never assumed.")
    if not svc["snowflake"].is_configured:
        st.warning("Snowflake is not configured.")
        return
    if st.button("Load recent history"):
        with st.spinner("Reading query history..."):
            st.session_state[f"{SK}recent"] = hist.recent(limit=20)
    res = st.session_state.get(f"{SK}recent")
    if res is None:
        return
    if not res.ok:
        st.error(f"Query history is not available ({res.error_category}): {res.message}")
        return
    if not res.profiles:
        st.info("Snowflake returned no matching queries.")
        return
    st.dataframe(pd.DataFrame([{"Query id": q, "Started": p.start_time, "Status": p.status, "Total elapsed (ms)": p.total_elapsed_ms,
                                "Bytes scanned": p.bytes_scanned, "Rows": p.rows_produced, "Warehouse": p.warehouse_name}
                               for q, p in res.profiles.items()]), width="stretch", hide_index=True)


def _tab_history(svc) -> None:
    ops = [r for r in svc["audit"].read_all() if r.module == "sql_optimizer"][-100:]
    st.markdown("#### Operation history (no SQL text or figures are stored)")
    if ops:
        st.dataframe(pd.DataFrame([{"Time (UTC)": r.timestamp, "Operation": r.operation_type, "Status": r.status,
                                    "Duration (ms)": r.duration_ms, "Error category": r.error_category} for r in reversed(ops)]),
                     width="stretch", hide_index=True)
    else:
        st.info("No optimizer operations yet.")


def render(svc: dict) -> None:
    st.markdown('<div class="hero"><h1>SQL Optimizer</h1><p>Analyze the structure of a query from its syntax tree, collect Snowflake '
                'EXPLAIN and query-history evidence, hand the facts to Claude Enterprise manually, then compare, validate and '
                'measure the optimized query.</p></div>', unsafe_allow_html=True)
    st.markdown('<div class="banner"><b>AI MODE: MANUAL HANDOFF.</b> No API call is made and Claude cannot run SQL. '
                f'<b>{esc(PERF_DISCLAIMER)}</b></div>', unsafe_allow_html=True)
    tabs = st.tabs(["1 · Analyze", "2 · Prompt", "3 · Optimized SQL", "4 · Verify and measure", "5 · Report",
                    "Snowflake history", "Expert review", "History"])
    for tab, fn in zip(tabs, (_tab_analyze, _tab_prompt, _tab_optimized, _tab_verify, _tab_report, _tab_snowflake)):
        with tab:
            fn(svc)
    with tabs[6]:
        st.caption("General SQL review (11 dimensions, A-H format) of any statement, independent of the optimization above.")
        sql_review.render(svc, embedded=True)
    with tabs[7]:
        _tab_history(svc)
