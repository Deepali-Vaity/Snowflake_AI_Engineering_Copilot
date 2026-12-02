"""Tool implementations for the workflow orchestrator. Each tool wraps an EXISTING service; none contains AI, none executes DDL/DML.

Tool signature: fn(workflow, services, prepare_only) -> {"input": str, "output": str, "skipped": bool, "note": str}.
Heavy data (prompts, structures, results) goes into ``workflow.ctx`` (memory only). Summaries go to ``ctx["summary_lines"]`` for the report,
each labelled with its provenance: deterministic result, actual Snowflake result, or MANUALLY PROVIDED CLAUDE RESPONSE.
"""
from __future__ import annotations

import re

from copilot.services.dq_engine import DqRule, suggest_rules, validate_rule
from copilot.services.etl_lineage import analyze_script
from copilot.services.etl_mapping import build_mapping
from copilot.services.migration_engine import compare_versions, extract_sql, validate_converted
from copilot.services.prompt_builder import MetadataContext, table_meta_from_structure
from copilot.services.sql_validator import validate_sql
from copilot.services.workflow_engine import Tool, ToolRegistry, classify


class ToolError(Exception):
    def __init__(self, message: str, category: str = "input"):
        super().__init__(message)
        self.message, self.error_category = message, category


_BLOCK = re.compile(r"```(?:sql|snowflake)?[ \t]*\r?\n(.*?)```", re.S | re.I)


def _p(wf, key, default=""):
    return wf.params.get(key, default) if wf.params.get(key) not in (None, "") else default


def _need(wf, key, label):
    v = _p(wf, key)
    if not v:
        raise ToolError(f"{label} is required for this workflow.", "input")
    return v


def _lines(wf) -> list:
    return wf.ctx.setdefault("summary_lines", [])


def _ref(table: str, default_db: str = "") -> tuple:
    p = [x.strip() for x in table.split(".") if x.strip()]
    if len(p) == 3:
        return tuple(p)
    if len(p) == 2 and default_db:
        return (default_db, p[0], p[1])
    raise ToolError(f"Table '{table}' must be DATABASE.SCHEMA.TABLE (or SCHEMA.TABLE with a default database).", "input")


def _db(svc) -> str:
    return svc["settings"].snowflake.database


def _need_snowflake(svc):
    if not svc["snowflake"].is_configured:
        raise ToolError("Snowflake is not configured, so this step cannot read metadata or run read-only checks. Configure .env and retry.", "configuration")


def sql_blocks(text: str) -> list:
    return [b.strip().rstrip(";") for b in _BLOCK.findall(text or "") if b.strip()]


# --------------------------------------------------------------------------------------------------- tools
def intake(wf, svc, prep):
    req = _need(wf, "requirement", "A requirement")
    c = classify(req)
    _lines(wf).append(f"Requirement intake (deterministic): {len(req):,} characters; keyword classifier suggests "
                      f"{c.wtype or 'no workflow'}; chosen workflow {wf.wtype}. This is a rule, not AI reasoning.")
    return {"input": f"requirement {len(req):,} characters", "output": f"suggested {c.wtype or 'none'}; running {wf.wtype}"}


def metadata(wf, svc, prep):
    _need_snowflake(svc)
    target = _need(wf, "target_table", "A target table (DATABASE.SCHEMA.TABLE)")
    refs = [_ref(target, _db(svc))] + [_ref(t, _db(svc)) for t in _p(wf, "source_tables", [])]
    ok, bad = svc["dq"].structures(refs)
    tgt = next((s for s in ok if (s.database.upper(), s.schema.upper(), s.name.upper()) == tuple(x.upper() for x in refs[0])), None)
    if tgt is None:
        cat = next((c for n, c, m in bad), "not_found")
        raise ToolError("Target table metadata could not be read: " + "; ".join(f"{n}: {m}" for n, c, m in bad), cat if cat in ("connection", "timeout", "permission", "not_found", "authentication", "configuration") else "query")
    wf.ctx.update(structures=ok, target=tgt, source_structs=[s for s in ok if s is not tgt], metadata_errors=bad)
    _lines(wf).append(f"Metadata (actual Snowflake INFORMATION_SCHEMA): {len(ok)} table(s) read" + (f"; NOT read: {', '.join(n for n, _, _ in bad)}" if bad else "") + ".")
    return {"input": f"{len(refs)} table(s) requested", "output": f"{len(ok)} structure(s) read" + (f", {len(bad)} failed" if bad else "")}


def _meta_ctx(wf) -> MetadataContext:
    return MetadataContext(source=tuple(table_meta_from_structure(s) for s in wf.ctx.get("source_structs", [])),
                           target=(table_meta_from_structure(wf.ctx["target"]),) if wf.ctx.get("target") else (),
                           origin="snowflake_information_schema" if wf.ctx.get("structures") else "none")


def sql_prompt(wf, svc, prep):
    req = _need(wf, "requirement", "A requirement")
    nc = _p(wf, "new_column")
    p = svc["handoff"].create_prompt("SQL_GENERATION", {
        "requirement": req, "constraints": "Return reviewed DDL/DML in separate blocks marked REVIEW REQUIRED BEFORE EXECUTION; do not drop or rewrite existing objects; keep existing columns unchanged."
        + (f" The new column is {nc}." if nc else ""), "output_expectations": f"Target table {wf.ctx['target'].qualified if wf.ctx.get('target') else _p(wf, 'target_table')}"}, _meta_ctx(wf))
    wf.ctx["prompt"] = p
    _lines(wf).append(f"SQL prompt (deterministic): handoff id {p.handoff_id}, {len(p.text):,} characters, metadata tables {', '.join(p.metadata_tables) or 'none'}.")
    return {"input": "requirement + metadata", "output": f"prompt {p.handoff_id}"}


def await_reply(wf, svc, prep):
    if wf.ctx.get("prompt") is None:
        return {"skipped": True, "output": "no prompt was needed"}
    return {"input": "copy the prompt, paste it into Claude Enterprise, paste the reply back", "output": f"waiting for a reply to {wf.ctx['prompt'].handoff_id}"}


def sql_validate(wf, svc, prep):
    blocks = sql_blocks(wf.ctx.get("reply_text", ""))
    if not blocks:
        raise ToolError("The reply contains no SQL block to validate.", "response_format")
    rows = []
    for b in blocks:
        v = validate_sql(b)
        rows.append((b, v.category, v.is_valid_syntax, v.is_executable))
    wf.ctx["sql_blocks"] = rows
    bad = [r for r in rows if not r[2]]
    ro = sum(1 for r in rows if r[3])
    _lines(wf).append(f"SQL validation (deterministic, SQLGlot Snowflake dialect; syntax only, not proof of correctness): {len(rows)} block(s), {len(bad)} with syntax errors, "
                      f"{ro} read-only SELECT(s), {len(rows) - ro} DDL/DML or other (to be reviewed and deployed by a person). Source: {wf.ctx.get('reply_origin', 'n/a')}.")
    if bad:
        raise ToolError(f"{len(bad)} SQL block(s) do not parse as Snowflake SQL; ask Claude to correct them.", "validation")
    return {"input": f"{len(blocks)} SQL block(s)", "output": f"{ro} read-only, {len(rows) - ro} need manual deployment"}


def etl_map(wf, svc, prep):
    load = "\n;\n".join(b for b, cat, ok, ex in wf.ctx.get("sql_blocks", []) if cat in ("DML", "DDL"))
    sc = analyze_script(load, wf.ctx.get("structures", [])) if load else None
    if not sc or not sc.statements:
        _lines(wf).append("ETL mapping: the reply has no data-loading statement (INSERT/MERGE/CREATE AS SELECT), so no mapping was derived.")
        return {"skipped": True, "output": "no loading statement"}
    m = sc.statements[0]
    mp = build_mapping(m, wf.ctx.get("structures", []), wf.ctx.get("target"), _p(wf, "target_table"))
    wf.ctx.update(etl_model=m, etl_mapping=mp, load_sql=load)
    c = mp.counts()
    _lines(wf).append(f"ETL mapping (INFERRED from SQL + metadata, not confirmed): {c['INFERRED - DIRECT']} direct, {c['INFERRED - DERIVED']} derived, {c['UNCERTAIN']} uncertain, {c['UNMAPPED']} target column(s) not loaded.")
    return {"input": f"{m.kind} into {m.target}", "output": f"{len(mp.rows)} mappings ({c['UNCERTAIN']} uncertain)"}


def dq_generate(wf, svc, prep):
    tgt = wf.ctx.get("target")
    if tgt is None:
        raise ToolError("No target metadata, so no DQ rules can be generated.", "input")
    rules = [r for r in suggest_rules(tgt) if not validate_rule(r, wf.ctx.get("structures", []))]
    wf.ctx["rules"] = rules
    nc = _p(wf, "new_column")
    note = (f" Rules for the new column {nc} need a business decision (nullability, format, accepted values) and were NOT invented." if nc else "")
    _lines(wf).append(f"DQ checks (deterministic generation, not yet run): {len(rules)} baseline rule(s) from metadata (NOT NULL columns and primary key).{note}")
    return {"input": f"{tgt.qualified} metadata", "output": f"{len(rules)} rule(s) generated, none executed"}


def test_generate(wf, svc, prep):
    from dataclasses import replace
    gen = svc["testgen"].generate(story=_p(wf, "requirement"), criteria=_p(wf, "criteria"), requirement=_p(wf, "requirement"), structures=wf.ctx.get("structures", []),
                                  target=_p(wf, "target_table"), sql=wf.ctx.get("load_sql", ""), rules=wf.ctx.get("rules", []))
    nc = _p(wf, "new_column")
    if nc and wf.ctx.get("target") is not None:
        t = wf.ctx["target"]
        sql = (f"SELECT COLUMN_NAME, DATA_TYPE, IS_NULLABLE FROM {t.database}.INFORMATION_SCHEMA.COLUMNS WHERE TABLE_SCHEMA = '{t.schema.upper()}' "
               f"AND TABLE_NAME = '{t.name.upper()}' AND COLUMN_NAME = '{nc.upper()}'")
        from copilot.services.testgen_engine import TestCase
        gen.cases.insert(0, TestCase("", f"New column {nc.upper()} exists on {t.name} with the agreed type", "Change deployed by a person in the test environment", "n/a", "1. Run the validation query.",
                                     "One row is returned with the agreed data type and nullability", validation_sql=sql, priority="High", category="Positive"))
        gen.missing_rules.append(f"{nc.upper()}: data type, nullability, default, allowed values and population rule must be agreed with the business.")
        gen.cases = [replace(c, test_id=f"TC-{i:03d}") for i, c in enumerate(gen.cases, 1)]
    wf.ctx["gen"] = gen
    _lines(wf).append(f"Test generation (deterministic rules): {len(gen.cases)} case(s), all NOT_RUN with no actual results; {len(gen.missing_rules)} missing business rule(s) flagged.")
    return {"input": "metadata, SQL, DQ rules", "output": f"{len(gen.cases)} cases, {len(gen.missing_rules)} missing rules"}


def approval(wf, svc, prep):
    n = sum(1 for r in wf.ctx.get("sql_blocks", []) if r[1] in ("DML", "DDL"))
    return {"input": f"{n} DDL/DML statement(s) await review" if n else "review the results above", "output": "waiting for a human decision (this application never executes DDL/DML)"}


def verify(wf, svc, prep):
    _need_snowflake(svc)
    t, nc = wf.ctx.get("target"), _p(wf, "new_column")
    if t is None:
        raise ToolError("No target metadata to verify.", "input")
    ok, bad = svc["dq"].structures([(t.database, t.schema, t.name)])
    if not ok:
        raise ToolError("Target metadata could not be re-read: " + "; ".join(m for _, _, m in bad), bad[0][1] if bad else "query")
    now = ok[0]
    present = now.has_column(nc) if nc else None
    run = svc["dq"].engine.run(wf.ctx.get("rules", []), [now]) if wf.ctx.get("rules") else None
    wf.ctx["verification"] = {"present": present, "run": run, "structure": now}
    cnt = {s: sum(1 for r in run.results if r.status == s) for s in ("PASS", "FAIL", "ERROR", "SKIPPED")} if run else {}
    line = "Read-only verification (actual Snowflake results): "
    if nc:
        line += (f"column {nc.upper()} IS present in {now.qualified}" if present else f"column {nc.upper()} is NOT present in {now.qualified} (the change has not been deployed, or was deployed elsewhere)") + "; "
    line += (f"baseline DQ checks PASS {cnt['PASS']}, FAIL {cnt['FAIL']}, ERROR {cnt['ERROR']}, SKIPPED {cnt['SKIPPED']}." if run else "no DQ rules were run.")
    _lines(wf).append(line)
    return {"input": "metadata re-read + baseline DQ SELECTs", "output": (f"column present: {present}; " if nc else "") + (f"DQ {cnt}" if run else "no DQ")}


def report(wf, svc, prep):
    gen = wf.ctx.get("gen")
    if gen is not None:
        _lines(wf).append(f"Test cases available for export: {len(gen.cases)}. Status of every case is NOT_RUN until a person records a result.")
    return {"input": "all step results", "output": "report ready"}


# ---- other workflows
def opt_analyze(wf, svc, prep):
    sql = _need(wf, "sql", "The SQL to optimize")
    db = _db(svc)
    ctx = svc["sqloptimizer"].prepare(sql, db, svc["settings"].snowflake.schema, run_explain=False)
    wf.ctx["opt"] = ctx
    s = ctx.structure
    _lines(wf).append(f"Structure analysis (deterministic, SQLGlot): complexity index {s.complexity_score} ({s.complexity_label}), {len(s.findings)} finding(s). The index is not a runtime prediction.")
    return {"input": f"SQL {len(sql):,} characters", "output": f"{len(s.findings)} findings"}


def opt_prompt(wf, svc, prep):
    p = svc["sqloptimizer"].create_prompt(wf.ctx["opt"], _p(wf, "requirement"))
    wf.ctx["prompt"] = p
    _lines(wf).append(f"Optimization prompt (deterministic): {p.handoff_id}.")
    return {"output": f"prompt {p.handoff_id}"}


def opt_compare(wf, svc, prep):
    new = extract_sql(wf.ctx.get("reply_text", ""), r"optimized\s+sql")
    if not new:
        raise ToolError("No optimized SQL block was found in the reply.", "response_format")
    c = svc["sqloptimizer"].compare(wf.ctx["opt"], new)
    _lines(wf).append(f"Original vs optimized (deterministic comparison, heuristic): {c.logic.summary if c.logic.comparable else c.logic.error}. No performance claim is made without measurement. "
                      f"Optimized SQL source: {wf.ctx.get('reply_origin')}.")
    return {"output": f"{len(c.groups)} changed group(s)"}


def etl_prepare(wf, svc, prep):
    sql = _need(wf, "sql", "The transformation SQL")
    from copilot.services.sql_developer_service import TableRef
    t = _ref(_p(wf, "target_table"), _db(svc)) if _p(wf, "target_table") else None
    ctx = svc["etl"].prepare(sql, _db(svc), svc["settings"].snowflake.schema, _p(wf, "requirement"), "", None, TableRef(*t) if t else None, load_metadata=svc["snowflake"].is_configured)
    if ctx.mapping is None:
        raise ToolError(ctx.script.error or "The SQL has no data-loading statement to document.", "input")
    wf.ctx["etl"] = ctx
    c = ctx.mapping.counts()
    _lines(wf).append(f"ETL analysis (inferred, not confirmed): {c['INFERRED - DIRECT']} direct, {c['INFERRED - DERIVED']} derived, {c['UNCERTAIN']} uncertain.")
    return {"output": f"{len(ctx.mapping.rows)} mappings"}


def etl_prompt(wf, svc, prep):
    items = svc["etl"].items_to_explain(wf.ctx["etl"])
    if not items:
        wf.ctx["prompt"] = None
        return {"skipped": True, "output": "no complex or uncertain logic"}
    wf.ctx["prompt"] = svc["etl"].create_prompt(wf.ctx["etl"], _p(wf, "requirement"), items)
    return {"output": f"prompt for {len(items)} column(s)"}


def etl_document(wf, svc, prep):
    d = svc["etl"].document_data(wf.ctx["etl"])
    wf.ctx["etl_files"] = svc["etl"].export(d)
    _lines(wf).append("ETL documentation generated: Markdown, Excel mapping and SQL reference (mappings inferred, not confirmed).")
    return {"output": "3 files generated"}


def dq_run(wf, svc, prep):
    _need_snowflake(svc)
    rules = wf.ctx.get("rules") or []
    if not rules:
        raise ToolError("No DQ rules to run.", "input")
    wf.ctx["run"] = svc["dq"].engine.run(rules, wf.ctx.get("structures", []))
    r = wf.ctx["run"]
    _lines(wf).append(f"DQ run (actual Snowflake results): PASS {sum(x.status == 'PASS' for x in r.results)}, FAIL {len(r.failed)}, ERROR {sum(x.status == 'ERROR' for x in r.results)}.")
    return {"output": f"{len(r.results)} rule(s) run", "input": "approved read-only SELECTs"}


def rca(wf, svc, prep):
    run = wf.ctx["run"]
    a, _, _ = svc["dq"].analyze(run, wf.ctx["rules"], wf.ctx.get("structures", []), _p(wf, "sql"))
    wf.ctx["analysis"] = a
    _lines(wf).append(f"Root-cause candidates (deterministic hypotheses, none confirmed): {len(a.candidates)}.")
    return {"output": f"{len(a.candidates)} potential causes"}


def rca_prompt(wf, svc, prep):
    run = wf.ctx["run"]
    if not run.failed:
        wf.ctx["prompt"] = None
        return {"skipped": True, "output": "no failed rule"}
    wf.ctx["prompt"] = svc["dq"].create_prompt(_p(wf, "requirement"), "", _p(wf, "target_table"), run, wf.ctx["analysis"], wf.ctx.get("structures", []), _p(wf, "sql"))
    return {"output": f"prompt {wf.ctx['prompt'].handoff_id}"}


def mig_convert(wf, svc, prep):
    m = svc["migration"].convert(_need(wf, "sql", "The legacy SQL"), _p(wf, "dialect", "Oracle"))
    wf.ctx["mig"] = m
    _lines(wf).append(f"SQLGlot conversion (DRAFT, deterministic): {len(m.conversions)} statement(s), {len(m.manual)} manual-review warning(s), {len(m.unsupported)} unsupported expression(s). Not proof of a successful migration.")
    return {"output": f"{len(m.manual)} manual-review items"}


def mig_prompt(wf, svc, prep):
    wf.ctx["prompt"] = svc["migration"].create_prompt(wf.ctx["mig"], _p(wf, "requirement"))
    return {"output": f"prompt {wf.ctx['prompt'].handoff_id}"}


def mig_validate(wf, svc, prep):
    sql = extract_sql(wf.ctx.get("reply_text", ""))
    v = validate_converted(sql) if sql else None
    if v is None or not v.statements:
        raise ToolError("No converted SQL block was found in the reply.", "response_format")
    cmp_ = compare_versions(wf.ctx["mig"].converted_sql, sql)
    wf.ctx["mig_validation"] = v
    _lines(wf).append(f"Converted SQL validation: syntax {'OK' if v.syntax_ok else 'ERRORS'} (SQLGlot only; not proof of equivalence); legacy constructs left: {', '.join(v.leftovers) or 'none'}; vs SQLGlot draft: {cmp_.get('summary') or 'n/a'}.")
    return {"output": "syntax OK" if v.syntax_ok else "syntax errors"}


def log_analyze(wf, svc, prep):
    wf.ctx["log"] = svc["loganalyzer"].analyze(_need(wf, "log_text", "The log text"), _p(wf, "filename", "log.txt"))
    a = wf.ctx["log"]
    _lines(wf).append(f"Log analysis (deterministic rules): {a.errors} error(s), {a.warnings} warning(s), {len(a.groups)} distinct pattern(s).")
    return {"output": f"{len(a.groups)} patterns"}


def log_prompt(wf, svc, prep):
    wf.ctx["prompt"] = svc["loganalyzer"].create_prompt(wf.ctx["log"], _p(wf, "requirement"))
    return {"output": f"prompt {wf.ctx['prompt'].handoff_id}"}


def test_prompt(wf, svc, prep):
    wf.ctx["prompt"] = svc["testgen"].create_prompt(_p(wf, "requirement"), _p(wf, "criteria"), _p(wf, "requirement"), wf.ctx.get("structures", []), _p(wf, "target_table"),
                                                    wf.ctx.get("load_sql", _p(wf, "sql")), wf.ctx.get("rules", []), wf.ctx["gen"])
    return {"output": f"prompt {wf.ctx['prompt'].handoff_id}"}


def build_registry() -> ToolRegistry:
    r = ToolRegistry()
    for name, fn, desc, kw in (
            ("intake", intake, "Record the requirement and show the keyword classification", {}), ("metadata", metadata, "Read table metadata (INFORMATION_SCHEMA)", {"safe_retry": True, "max_retries": 2}),
            ("sql_prompt", sql_prompt, "Generate the SQL development prompt", {}), ("await_reply", await_reply, "Wait for a manually pasted Claude reply", {}),
            ("sql_validate", sql_validate, "Parse and classify SQL from the reply", {}), ("etl_map", etl_map, "Infer the source-to-target mapping", {}),
            ("dq_generate", dq_generate, "Generate baseline DQ rules (no execution)", {}), ("test_generate", test_generate, "Generate deterministic test cases", {}),
            ("approval", approval, "Human approval checkpoint", {}), ("verify", verify, "Read-only verification (metadata + SELECT checks)", {"safe_retry": True, "max_retries": 2}),
            ("report", report, "Collect the final report", {}), ("opt_analyze", opt_analyze, "AST analysis for optimization", {}), ("opt_prompt", opt_prompt, "Optimization prompt", {}),
            ("opt_compare", opt_compare, "Compare original and optimized SQL", {}), ("etl_prepare", etl_prepare, "Parse SQL and read metadata for documentation", {"safe_retry": True, "max_retries": 2}),
            ("etl_prompt", etl_prompt, "Prompt for complex ETL logic", {}), ("etl_document", etl_document, "Generate ETL documents", {}),
            ("dq_run", dq_run, "Run approved DQ SELECT checks", {"safe_retry": True, "max_retries": 1}), ("rca", rca, "Deterministic root-cause candidates", {}), ("rca_prompt", rca_prompt, "RCA prompt", {}),
            ("mig_convert", mig_convert, "SQLGlot conversion", {}), ("mig_prompt", mig_prompt, "Migration prompt", {}), ("mig_validate", mig_validate, "Validate converted SQL", {}),
            ("log_analyze", log_analyze, "Parse and classify a log", {}), ("log_prompt", log_prompt, "Log analysis prompt", {}), ("test_prompt", test_prompt, "Test generation prompt", {})):
        r.register(Tool(name, fn, desc, **kw))
    return r
