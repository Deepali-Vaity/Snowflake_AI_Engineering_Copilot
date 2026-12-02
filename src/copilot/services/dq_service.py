"""Data Quality and RCA workflow service: rules -> run (SELECT only) -> samples/evidence -> deterministic candidates ->
manual Claude handoff -> reports. No AI is called; no data is modified."""
from __future__ import annotations

import time
from pathlib import Path

from copilot.services.audit_service import STATUS_FAILURE, STATUS_SUCCESS, AuditService
from copilot.services.dq_engine import FAIL, DqEngine, DqRule, results_csv
from copilot.services.etl_lineage import analyze_script
from copilot.services.etl_mapping import build_mapping
from copilot.services.handoff_service import HandoffCenterService
from copilot.services.metadata_service import MetadataService
from copilot.services.prompt_builder import MetadataContext, table_meta_from_structure
from copilot.services.rca_engine import (
    RcaAnalysis, analyze, build_report, build_workbook, evidence_queries, prompt_inputs, reply_warnings,
)
from copilot.services.safe_sql import SQLValidationError
from copilot.services.snowflake_service import SnowflakeServiceError
from copilot.utils.redaction import redact_text

MODULE = "data_quality"


class DqRcaService:
    def __init__(self, engine: DqEngine, metadata: MetadataService, handoff: HandoffCenterService, audit: AuditService):
        self.engine, self._meta, self._hc, self._audit = engine, metadata, handoff, audit

    def _rec(self, op, ok, start, cat="none"):
        self._audit.record(MODULE, op, STATUS_SUCCESS if ok else STATUS_FAILURE, (time.perf_counter() - start) * 1000, cat)

    def tables(self, database: str):
        return self._meta.browse_database(database)

    def structures(self, refs) -> tuple:
        """([TableStructure], [(table, category, message)]) for (database, schema, table) tuples."""
        ok, bad = [], []
        for ref, res in zip(refs, self._meta.table_structures(list(refs))):
            (ok.append(res.structure) if res.structure is not None else bad.append((".".join(ref), res.error_category, res.error_message)))
        return ok, bad

    def structures_for_rules(self, rules, default_database: str = "") -> tuple:
        refs = {}
        for r in rules:
            names = [r.table, (r.params or {}).get("ref_table", ""), (r.params or {}).get("source_table", "")]
            for n in filter(None, names):
                p = n.split(".")
                db, sch, t = (p[-3] if len(p) >= 3 else default_database), p[-2], p[-1]
                if db:
                    refs[(db.upper(), sch.upper(), t.upper())] = (db, sch, t)
        return self.structures(list(refs.values())) if refs else ([], [])

    def collect(self, run, rules, structures, include_samples: bool = True, sample_limit: int = 10, mapping=None) -> tuple:
        """Real failing-record samples and evidence-query results for the FAILED rules (read-only SELECTs)."""
        start = time.perf_counter()
        by_id = {r.rule_id: r for r in rules}
        samples, evidence, bad = {}, {}, False
        for res in run.results:
            rule = by_id.get(res.rule_id)
            if res.status != FAIL or rule is None:
                continue
            if include_samples:
                samples[res.rule_id] = self.engine.samples(rule, structures, sample_limit)
            ev = []
            for label, sql in evidence_queries(rule, res, structures, mapping):
                try:
                    r = self.engine.query(sql, max_rows=5)
                    ev.append((label, tuple(r.columns), tuple(r.rows)))
                except (SnowflakeServiceError, SQLValidationError) as exc:
                    bad = True
                    ev.append((label, ("error",), ((getattr(exc, "message", str(exc)),),)))
            evidence[res.rule_id] = ev
        self._rec("rca_evidence", not bad, start, "query" if bad else "none")
        return samples, evidence

    def analyze(self, run, rules, structures, sql: str = "", samples=None, evidence=None) -> tuple:
        """-> (RcaAnalysis, mapping or None, EtlScript or None)"""
        start = time.perf_counter()
        by_id = {r.rule_id: r for r in rules}
        model = mapping = script = None
        if sql.strip():
            script = analyze_script(sql, structures)
            tables = [by_id[r.rule_id].table for r in run.results if r.status == FAIL and r.rule_id in by_id]
            model = script.pick(tables[0].split(".", 1)[-1] if tables else "")
            if model is not None:
                mapping = build_mapping(model, structures, None, "")
        ev = {k: [e for e in v if e[1] != ("error",)] for k, v in (evidence or {}).items()}
        a = analyze(run.results, by_id, structures, model, mapping, script.other if script else (), samples, ev)
        self._rec("rca_analyze", True, start)
        return a, mapping, script

    def evidence_queries_for(self, run, rules, structures, mapping=None) -> list:
        by_id = {r.rule_id: r for r in rules}
        return [(r.rule_id, lbl, sql) for r in run.results if r.status == FAIL and r.rule_id in by_id
                for lbl, sql in evidence_queries(by_id[r.rule_id], r, structures, mapping)]

    def create_prompt(self, requirement, source, target, run, analysis: RcaAnalysis, structures, sql="", samples=None, include_samples=False, logs=""):
        start = time.perf_counter()
        text = ""
        if include_samples and samples:
            parts = []
            for rid, items in samples.items():
                for label, cols, rows, _ in items:
                    if rows:
                        parts.append(f"{rid} / {label}: columns {', '.join(map(str, cols))}\n" + "\n".join(" | ".join(map(str, r)) for r in rows[:10]))
            text = redact_text("\n\n".join(parts))
        inputs = prompt_inputs(requirement, source, target, run, analysis, sql, text, redact_text(logs))
        ctx = MetadataContext(target=tuple(table_meta_from_structure(s) for s in structures), origin="snowflake_information_schema" if structures else "none")
        try:
            p = self._hc.create_prompt("RCA", inputs, ctx)
        except Exception as exc:
            self._audit.record(MODULE, "rca_prompt", "REJECTED", (time.perf_counter() - start) * 1000, getattr(exc, "error_category", "input"))
            raise
        self._rec("rca_prompt", True, start)
        return p

    def check_reply(self, prompt, text, origin_confirmed=False) -> tuple:
        base = self._hc.submit_and_validate(prompt, text, origin_confirmed)
        return base, reply_warnings(text)

    def exports(self, run, analysis, decisions=None, samples=None, reply=None, requirement="") -> dict:
        start = time.perf_counter()
        out = {"md": build_report(run, analysis, decisions, samples, reply, requirement), "csv": results_csv(run.results),
               "xlsx": build_workbook(run, analysis, decisions)}
        self._rec("rca_export", True, start)
        return out

    def save_exports(self, files: dict, outputs_dir: Path, run_id: str) -> list:
        folder = Path(outputs_dir) / "rca_reports" / run_id
        folder.mkdir(parents=True, exist_ok=True)
        paths = []
        for ext, content in files.items():
            p = folder / f"dq_rca_report.{ext}"
            p.write_bytes(content) if isinstance(content, bytes) else p.write_text(content, encoding="utf-8", newline="")
            paths.append(p)
        return paths
