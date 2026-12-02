"""Downloadable optimization report: figures must come from inputs; nothing is implied without evidence."""
from copilot.services.optimization_report import ReportData, build_report
from copilot.services.sql_structure import PERF_DISCLAIMER
from tests.optimizer_fixtures import OPT_ORIGINAL, OPT_REWRITE, make_prompt, optimization_reply
from tests.test_sql_optimizer_service import DB, SCH, build, run_measure

NOW = "2026-12-01 10:00:00"


def report(tmp_path, *, optimized=True, explain=False, measure=False, reply=False, **kw):
    if measure:
        opt, conn, _, _, ctx, m = run_measure(tmp_path, [1000, 1200, 1100], [600, 640, 620])
    else:
        opt, conn, _, _ = build(tmp_path)
        ctx, m = opt.prepare(OPT_ORIGINAL, DB, SCH, run_explain=explain), None
    cmpn = opt.compare(ctx, OPT_REWRITE, run_plan=explain) if optimized else None
    rep = None
    if reply:
        p = opt.create_prompt(ctx, "goal")
        rep = opt.check_reply(p, ctx, optimization_reply(p, summary_extra=" It is 10x faster."), True)
    return build_report(ReportData(ctx, NOW, OPT_REWRITE if optimized else "", "USER-PROVIDED SQL", comparison=cmpn,
                                   measurement=m, reply=rep, **kw)), m


def test_disclaimer_is_exact_and_sits_at_the_top(tmp_path):
    text, _ = report(tmp_path)
    assert PERF_DISCLAIMER == ("A structurally simpler query is not necessarily faster. "
                               "Performance must be measured using actual Snowflake execution evidence.")
    assert f"> **Disclaimer.** {PERF_DISCLAIMER}" in text and text.index("Disclaimer") < text.index("## 1. Summary")


def test_without_measurement_the_report_says_so_and_claims_nothing(tmp_path):
    text, _ = report(tmp_path)
    assert "No performance measurement was taken" in text
    assert "No claim is made that the optimized query is faster" in text
    assert "%" not in text.split("## 9.")[1].split("## 10.")[0]


def test_report_without_optimized_sql(tmp_path):
    text, _ = report(tmp_path, optimized=False)
    assert "Optimized query supplied: no" in text and "None supplied." in text and "## 6." not in text


def test_plan_figures_are_labelled_as_estimates_and_match_snowflake(tmp_path):
    text, _ = report(tmp_path, explain=True)
    assert "compile-time plan estimates, not measured execution" in text
    assert "463,872 bytes" in text and "partitionsTotal | 2" in text
    assert "Not collected (EXPLAIN was not run)." not in text.split("### EXPLAIN plan of the original")[1].split("## 5.")[0]
    nope, _ = report(tmp_path / "b")
    assert "Not collected (EXPLAIN was not run)." in nope


def test_measurement_table_uses_only_history_figures(tmp_path):
    text, m = report(tmp_path, measure=True)
    sec = text.split("## 9.")[1].split("## 10.")[0]
    for qid in (r.query_id for r in m.records):
        assert qid in sec
    assert "1,100 ms" in sec and "620 ms" in sec and "463,872 bytes" in sec and "200,000 bytes" in sec
    assert m.verdict in sec and "result cache disabled" in sec and "No performance measurement was taken" not in text


def test_missing_profiles_are_n_a_not_zero(tmp_path):
    opt, conn, _, _ = build(tmp_path, history=lambda q: None)
    ctx = opt.prepare(OPT_ORIGINAL, DB, SCH)
    m = opt.measure(ctx, OPT_REWRITE, opt._sd.analyze(OPT_ORIGINAL, ctx.review.load), opt._sd.analyze(OPT_REWRITE, ctx.review.load), 1, True)
    text = build_report(ReportData(ctx, NOW, OPT_REWRITE, measurement=m))
    sec = text.split("## 9.")[1].split("## 10.")[0]
    assert "n/a" in sec and " 0 ms" not in sec and "No performance conclusion" in sec


def test_reply_validation_section_lists_unsupported_figures(tmp_path):
    text, _ = report(tmp_path, reply=True, handoff_id="hand-x", origin_confirmed=True)
    sec = text.split("## 7.")[1].split("## 8.")[0]
    assert "10x faster" in sec and "unsupported_performance_claim" in sec
    assert "handoff hand-x; origin confirmed by the user" in text


def test_origin_not_confirmed_is_stated(tmp_path):
    text, _ = report(tmp_path, handoff_id="hand-y", origin_confirmed=False)
    assert "origin NOT confirmed" in text


def test_pipes_in_cells_are_escaped(tmp_path):
    opt, _, _, _ = build(tmp_path)
    ctx = opt.prepare("SELECT a.CUSTOMER_ID || 'x|y' AS k FROM RAW.CUSTOMER_ALERT a WHERE a.ALERT_ID > 1", DB, SCH)
    text = build_report(ReportData(ctx, NOW))
    assert "## 3." in text
    from copilot.services.optimization_report import _c
    assert _c("a|b") == "a\\|b"


def test_section_11_states_limits(tmp_path):
    text, _ = report(tmp_path)
    assert "## 11. What this report does not establish" in text and "not proof" in text.lower() or "heuristic" in text
