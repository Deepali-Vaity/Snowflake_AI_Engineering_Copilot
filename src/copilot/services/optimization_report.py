"""Downloadable optimization report (Markdown).

Every figure in the report is copied from an object produced by Snowflake (EXPLAIN, query history) or by the app's own
deterministic analysis. When something was not collected, the report says so; it never estimates, rounds up or implies
an improvement. The mandatory disclaimer sits at the top.
"""
from __future__ import annotations

from dataclasses import dataclass

from copilot.services.sql_optimizer_service import Measurement, OptimizationComparison, OptimizationContext
from copilot.services.sql_structure import PERF_DISCLAIMER, structure_text


@dataclass
class ReportData:
    ctx: OptimizationContext
    generated_at: str
    optimized_sql: str = ""
    provenance: str = ""                     # e.g. "MANUALLY PROVIDED CLAUDE RESPONSE" or "USER-PROVIDED SQL"
    origin_confirmed: bool = False
    handoff_id: str = ""
    reply: object | None = None              # OptimizationReply
    comparison: OptimizationComparison | None = None
    result_comparison: object | None = None  # ResultComparison
    measurement: Measurement | None = None


def _c(v) -> str:
    return " ".join(str(v if v is not None else "").split()).replace("|", "\\|")


def _fmt_bytes(n) -> str:
    if n is None:
        return "not reported"
    n = int(n)
    for unit, size in (("GB", 1 << 30), ("MB", 1 << 20), ("KB", 1 << 10)):
        if n >= size:
            return f"{n:,} bytes ({n / size:.1f} {unit})"
    return f"{n:,} bytes"


def _ms(v) -> str:
    return "not reported" if v is None else f"{v:,.0f} ms"


def _table(headers, rows) -> list:
    return ["| " + " | ".join(headers) + " |", "|" + "|".join("---" for _ in headers) + "|"] + \
           ["| " + " | ".join(_c(x) for x in r) + " |" for r in rows] + [""]


def _plan_section(title, plan) -> list:
    out = [f"### {title}"]
    if plan is None:
        return out + ["Not collected (EXPLAIN was not run).", ""]
    if not plan.ok:
        return out + [f"EXPLAIN failed ({plan.error_category}): {_c(plan.message)}", ""]
    g = plan.global_stats
    out.append("Figures below come from Snowflake's EXPLAIN. They are **compile-time plan estimates, not measured "
               "execution**: the query was not run.")
    out += _table(["Item", "Value"], [("partitionsTotal", g.get("partitionsTotal")), ("partitionsAssigned", g.get("partitionsAssigned")),
                                      ("bytesAssigned", _fmt_bytes(g.get("bytesAssigned")))])
    if plan.scans:
        out += _table(["Table scanned", "Alias", "Columns read", "partitionsAssigned / Total", "bytesAssigned"],
                      [(r.get("objects"), r.get("alias"), r.get("expressions"),
                        f"{r.get('partitionsAssigned')} / {r.get('partitionsTotal')}", _fmt_bytes(r.get("bytesAssigned")))
                       for r in plan.scans])
    return out


def build_report(d: ReportData) -> str:
    ctx, cmpn, m = d.ctx, d.comparison, d.measurement
    s = ctx.structure
    L = ["# SQL Optimization Report", "", f"- Generated: {d.generated_at} UTC",
         f"- Optimized SQL provenance: {d.provenance or 'none supplied'}"
         + (f" (handoff {d.handoff_id}; origin {'confirmed by the user' if d.origin_confirmed else 'NOT confirmed'})" if d.handoff_id else ""),
         "", f"> **Disclaimer.** {PERF_DISCLAIMER}", "",
         "## 1. Summary", ""]
    rc = d.result_comparison
    L += [f"- Optimized query supplied: {'yes' if d.optimized_sql else 'no'}",
          f"- Snowflake EXPLAIN collected for the original: {'yes' if ctx.plan is not None and ctx.plan.ok else 'no'}",
          "- Result sets compared on real data: " + ("not done" if rc is None else
                                                    {True: "identical on the data as it is now", False: "DIFFERENT",
                                                     None: "inconclusive"}[rc.identical]),
          "- Execution measured with query history: " + ("no. **No claim is made that the optimized query is faster, slower, "
                                                         "cheaper or scans less.**" if m is None else
                                                         f"yes ({m.runs} run(s) per query)"),
          f"- Result-affecting changes detected by the application: "
          + (str(len(cmpn.logic.result_affecting)) if cmpn and cmpn.logic.comparable else "not assessed"), ""]

    L += ["## 2. Original SQL", "", "```sql", ctx.sql.strip(), "```", ""]
    if ctx.formatted.ok:
        L += ["Formatted (" + ctx.formatted.note + ")", "", "```sql", ctx.formatted.text, "```", ""]

    L += ["## 3. Structure of the original (derived from the SQL text; nothing measured)", ""]
    if s.parse_ok:
        L += _table(["Metric", "Value"], [(k.replace("_", " "), v) for k, v in s.metrics.items()] +
                    [("complexity index (weighted count of features; NOT a runtime prediction)", f"{s.complexity_score} ({s.complexity_label})")])
        L += ["```text", structure_text(s), "```", ""]
    else:
        L += [f"Not available: {s.error}", ""]

    L += ["## 4. Snowflake evidence for the original", ""] + _plan_section("EXPLAIN plan of the original", ctx.plan)

    L += ["## 5. Optimized SQL", ""]
    if d.optimized_sql:
        L += ["```sql", d.optimized_sql.strip(), "```", ""]
    else:
        L += ["None supplied.", ""]

    if cmpn is not None:
        L += ["## 6. Differences between original and optimized", "", "### Structure metrics (before / after)", ""]
        L += _table(["Metric", "Before", "After", "Change"], [(r.name, r.before, r.after, f"{r.delta:+g}") for r in cmpn.metrics])
        if not cmpn.logic.comparable:
            L += [f"Logic comparison not possible: {cmpn.logic.error}", ""]
        else:
            L += [f"Logic comparison: {cmpn.logic.summary}", f"_{cmpn.logic.note}_", ""]
            for group, changes in cmpn.groups.items():
                L += [f"### Changed {group.lower()}", ""] + [
                    f"- {c.text}" + ("" if c.affects_results else " (presentation only)") for c in changes] + [""]
            if not cmpn.groups:
                L += ["No changed filters, joins or aggregations were detected.", ""]
        L += ["### Static findings", "",
              f"- Resolved by the optimized SQL: {len(cmpn.resolved)}", f"- New warnings/errors introduced: {len(cmpn.introduced)}"]
        L += [f"  - [{f.level}] {f.check}: {_c(f.message)}" for f in cmpn.introduced]
        L += [f"- Structural findings resolved: {len(cmpn.structural_resolved)}; new structural warnings: {len(cmpn.structural_introduced)}", ""]
        L += _plan_section("EXPLAIN plan of the optimized SQL", cmpn.plan_after)
        if cmpn.plan_delta:
            L += ["### EXPLAIN estimate comparison (plan estimates, not execution)", ""]
            L += _table(["Figure", "Original", "Optimized"], [(k, *(v if v else (None, None))) for k, v in cmpn.plan_delta.items()])

    if d.reply is not None:
        L += ["## 7. Validation of the pasted reply", "", f"- Reply validation: **{d.reply.status}**",
              f"- Unsupported performance figures in the reply: {len(d.reply.unsupported_performance_claims)}"]
        L += [f"  - \"{_c(x)}\"" for x in d.reply.unsupported_performance_claims]
        L += [f"- Unsupported execution claims: {len(d.reply.execution_claims)}", ""]
        for i in [i for i in d.reply.all_issues if i.level in ("error", "warning")]:
            L.append(f"- [{i.level}] {i.code}: {_c(i.message)}")
        L.append("")

    L += ["## 8. Result comparison on real data", ""]
    if rc is None:
        L += ["Not run.", ""]
    else:
        L += [f"- Original returned {rc.rows_original:,} row(s); optimized returned {rc.rows_corrected:,} row(s).",
              "- Outcome: " + {True: "**identical** on the data as it is now (row order ignored). This is evidence for today's "
                                     "data only, not proof of equivalence.",
                              False: "**DIFFERENT**. The optimized query does not return the same result.",
                              None: "**inconclusive** (" + _c(rc.inconclusive_reason) + ")"}[rc.identical], ""]

    L += ["## 9. Measured execution (Snowflake query history)", ""]
    if m is None:
        L += ["No performance measurement was taken. This report makes no claim about speed, scanned bytes, partitions or cost.", ""]
    else:
        L += [f"Source: INFORMATION_SCHEMA.QUERY_HISTORY for the {len(m.records)} runs executed by this application "
              "(result cache disabled). Partitions scanned and spilled bytes are not provided by this view and are not shown.", ""]
        rows = []
        for r in m.records:
            p = m.profiles.get(r.query_id)
            rows.append((r.label, r.run, r.query_id, r.rows, "n/a" if p is None else _ms(p.total_elapsed_ms),
                         "n/a" if p is None else _ms(p.compilation_ms), "n/a" if p is None else _ms(p.execution_ms),
                         "n/a" if p is None else _fmt_bytes(p.bytes_scanned), "n/a" if p is None else p.status))
        L += _table(["Query", "Run", "Query id", "Rows", "Total elapsed", "Compilation", "Execution", "Bytes scanned", "Status"], rows)
        for label in ("original", "optimized"):
            sm = m.summary.get(label)
            if sm:
                e = sm["elapsed_ms"]
                L.append(f"- {label}: elapsed median {_ms(e.median)} (min {_ms(e.minimum)}, max {_ms(e.maximum)}, n={e.n}); "
                         f"bytes scanned median {_fmt_bytes(sm['bytes_scanned'].median)}")
        L += ["", f"**{m.verdict}**", ""] + [f"- {n}" for n in m.notes] + [""]

    conf = list(getattr(d.reply, "confirmations", ()) or ())
    L += ["## 10. Needs human confirmation", ""]
    L += [f"- {c}" for c in conf] or ["- None were listed in the reply."]
    if cmpn and cmpn.logic.comparable and cmpn.logic.result_affecting:
        L += ["- The application detected changes that can alter results (section 6). A person must confirm they are intended."]
    L += ["", "## 11. What this report does not establish", "",
          "- That the optimized SQL is semantically equivalent (the structural comparison is a heuristic; the result comparison covers today's data only).",
          "- That the optimized SQL is faster or cheaper. Only section 9, when present, contains execution evidence, and only for those runs.",
          "- Anything about data volumes, clustering or warehouse sizes beyond the figures shown above.", ""]
    return "\n".join(L)
