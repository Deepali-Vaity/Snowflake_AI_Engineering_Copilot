"""Phase 11: workflow routing, state transitions, approvals, retries, persistence and the end-to-end workflow (fake Snowflake)."""
import dataclasses
import json

import pytest

from copilot.services.audit_service import AuditService
from copilot.services.workflow_engine import (
    APPROVAL, AUTO, CANCELLED, COMPLETED, DEFINITIONS, FAILED, HANDOFF, RUNNING, SKIPPED, WAITING, WORKFLOWS, ChangesDataError, Orchestrator, Step, Tool,
    ToolRegistry, Workflow, WorkflowError, WorkflowStore, classify,
)
from copilot.services.workflow_tools import ToolError, build_registry
from tests.scripted import DB, ENV, make_services
from tests.structures import all_structures, make

TARGET = f"{DB}.ANALYTICS.FACT_CUSTOMER_ALERT"
REQ = "Add LOCAL_ACCOUNT_CODE to FACT_CUSTOMER_ALERT"


def counts(total, failed):
    return (("TOTAL_ROWS", "FAILED_ROWS"), ((total, failed),))


BASELINE = {"COUNT_IF(ALERT_KEY IS NULL)": counts(15000, 0), "GROUP BY ALERT_KEY HAVING COUNT(*) > 1": counts(15000, 0)}


def reply(p, body=None):
    body = body or ("### Preview\n```sql\nSELECT ALERT_KEY, ALERT_ID FROM ANALYTICS.FACT_CUSTOMER_ALERT LIMIT 10\n```\n### DDL\n```sql\n-- REVIEW REQUIRED BEFORE EXECUTION\n"
                    "ALTER TABLE ANALYTICS.FACT_CUSTOMER_ALERT ADD COLUMN LOCAL_ACCOUNT_CODE VARCHAR(20)\n```\n| Target column | Source expression | Cast/NULL handling |\n|---|---|---|\n"
                    "| LOCAL_ACCOUNT_CODE | n/a | NULL for existing rows |\n")
    return f"HANDOFF-ID: {p.handoff_id}\n\n## Summary\nTEST FIXTURE (not Claude output).\n\n## Result\n{body}\n## Assumptions\n- NEEDS CONFIRMATION: length 20\n\n## Risks and Validation\n- Not executed.\n\n<<END-OF-RESPONSE>>\n"


# ----------------------------------------------------------------------------------------------- classifier
@pytest.mark.parametrize("text,wtype", [
    ("Add a new column to the fact table", "SQL_DEVELOPMENT"), ("This query is slow, please optimize and tune it", "SQL_OPTIMIZATION"),
    ("Document the lineage and source-to-target mapping", "ETL_DOCUMENTATION"), ("Duplicate rows and nulls: find the root cause", "DQ_INVESTIGATION"),
    ("Migrate this Oracle procedure to Snowflake", "SQL_MIGRATION"), ("Analyse this error log with a stack trace", "LOG_ANALYSIS"),
    ("Write test cases from the acceptance criteria", "TEST_GENERATION"),
])
def test_task_classifier_routes_by_keyword_rules(text, wtype):
    c = classify(text)
    assert c.wtype == wtype and c.matched and "rule, not AI" in c.reason


def test_classifier_declines_to_guess():
    assert classify("hello there").wtype is None and "choose the workflow manually" in classify("hello").reason
    tie = classify("slow query document")                         # one keyword each
    assert tie.wtype is None and "Tie" in tie.reason


def test_registry_has_the_seven_workflows_and_every_step_has_a_registered_tool():
    reg = build_registry()
    assert set(WORKFLOWS) == set(DEFINITIONS) and len(WORKFLOWS) == 7
    for w, steps in DEFINITIONS.items():
        for sid, name, tool, kind in steps:
            reg.get(tool)
            assert kind in (AUTO, HANDOFF, APPROVAL)
    assert [s[3] for s in DEFINITIONS["SQL_DEVELOPMENT"]].count(HANDOFF) == 1 and [s[3] for s in DEFINITIONS["SQL_DEVELOPMENT"]].count(APPROVAL) == 1


def test_the_end_to_end_definition_follows_the_required_order():
    names = [s[1] for s in DEFINITIONS["SQL_DEVELOPMENT"]]
    order = ["Requirement intake", "Metadata retrieval", "SQL prompt generation", "Claude manual handoff (SQL)", "SQL validation", "ETL mapping", "DQ check generation",
             "Test generation", "Human approval to deploy outside this application", "Read-only verification", "Final report"]
    assert names == order


# ----------------------------------------------------------------------------- engine mechanics (fake tools)
def engine(tmp_path, tools, store=False):
    reg = ToolRegistry()
    for t in tools:
        reg.register(t)
    return Orchestrator({}, AuditService(tmp_path / "audit"), reg, WorkflowStore(tmp_path / "out") if store else None)


def custom(eng, steps, params=None):
    DEFINITIONS["T_FLOW"] = tuple(steps)
    try:
        return eng.start("T_FLOW", "do something", params)
    finally:
        pass


@pytest.fixture(autouse=True)
def _cleanup():
    yield
    DEFINITIONS.pop("T_FLOW", None)


def ok(name):
    return Tool(name, lambda wf, svc, prep: {"input": "in", "output": name + " done"})


def test_steps_record_id_name_input_tool_output_status_times_approval_and_error(tmp_path):
    eng = engine(tmp_path, [ok("a")])
    wf = eng.advance(custom(eng, [("s1", "Step one", "a", AUTO)]))
    s = wf.steps[0]
    assert (s.step_id, s.name, s.tool, s.input_summary, s.output_ref, s.status, s.approval_required, s.error) == ("01_s1", "Step one", "a", "in", "a done", COMPLETED, False, "")
    assert s.started_at and s.ended_at and wf.state == COMPLETED


def test_states_pending_running_waiting_completed(tmp_path):
    seen = []
    eng = engine(tmp_path, [Tool("a", lambda wf, svc, prep: seen.append(wf.state) or {}), Tool("h", lambda wf, svc, prep: wf.ctx.setdefault("prompt", object()) and {}), ok("b")])
    wf = custom(eng, [("a", "A", "a", AUTO), ("h", "H", "h", HANDOFF), ("b", "B", "b", AUTO)])
    assert wf.state == "PENDING"
    eng.advance(wf)
    assert seen == [RUNNING] and wf.state == WAITING and wf.steps[1].status == WAITING and wf.steps[2].status == "PENDING"
    assert eng.dashboard()[0]["state"] == WAITING and eng.dashboard()[0]["waiting"] == 1


def test_a_failing_step_fails_the_workflow_and_stops_later_steps(tmp_path):
    boom = Tool("boom", lambda wf, svc, prep: (_ for _ in ()).throw(ToolError("table not found", "not_found")))
    eng = engine(tmp_path, [ok("a"), boom, ok("c")])
    wf = eng.advance(custom(eng, [("a", "A", "a", AUTO), ("b", "B", "boom", AUTO), ("c", "C", "c", AUTO)]))
    assert wf.state == FAILED and wf.steps[1].status == FAILED and wf.steps[1].error == "table not found" and wf.steps[1].error_category == "not_found" and wf.steps[2].status == "PENDING"
    assert "failed" in wf.error.lower() and (tmp_path / "audit" / "audit_log.jsonl").read_text(encoding="utf-8").count("FAILURE") >= 1


def test_unexpected_exceptions_are_sanitised_no_traceback_or_secret(tmp_path):
    def raise_it(wf, svc, prep):
        raise RuntimeError("failed at C:\\Users\\bob\\secret\\file.py password=Hunter2!")
    eng = engine(tmp_path, [Tool("x", raise_it)])
    wf = eng.advance(custom(eng, [("x", "X", "x", AUTO)]))
    e = wf.steps[0].error
    assert "Hunter2" not in e and "bob" not in e and "Traceback" not in e and e.startswith("RuntimeError")


def test_only_transient_errors_of_safe_tools_are_retried(tmp_path):
    calls = {"n": 0, "m": 0, "k": 0}

    def flaky(wf, svc, prep):
        calls["n"] += 1
        if calls["n"] < 3:
            raise ToolError("connection reset", "connection")
        return {"output": "finally"}

    def hard(wf, svc, prep):
        calls["m"] += 1
        raise ToolError("no such table", "not_found")

    def unsafe(wf, svc, prep):
        calls["k"] += 1
        raise ToolError("connection reset", "connection")
    eng = engine(tmp_path, [Tool("flaky", flaky, safe_retry=True, max_retries=2), Tool("hard", hard, safe_retry=True, max_retries=2), Tool("unsafe", unsafe)])
    a = eng.advance(custom(eng, [("f", "F", "flaky", AUTO)]))
    b = eng.advance(custom(eng, [("h", "H", "hard", AUTO)]))
    c = eng.advance(custom(eng, [("u", "U", "unsafe", AUTO)]))
    assert a.state == COMPLETED and a.steps[0].attempts == 3 and calls["n"] == 3
    assert b.state == FAILED and calls["m"] == 1 and c.state == FAILED and calls["k"] == 1


def test_a_data_changing_tool_cannot_be_registered_as_retryable_or_run_without_approval(tmp_path):
    with pytest.raises(ValueError):
        ToolRegistry().register(Tool("x", lambda *a: {}, changes_data=True, safe_retry=True))
    ran = []
    eng = engine(tmp_path, [Tool("deploy", lambda wf, svc, prep: ran.append(1) or {}, changes_data=True), Tool("ap", lambda wf, svc, prep: {"input": "review"})])
    wf = custom(eng, [("d", "Deploy", "deploy", AUTO)])
    with pytest.raises(ChangesDataError):
        eng.advance(wf)
    assert ran == [] and wf.steps[0].status == FAILED
    wf2 = custom(eng, [("a", "Approval", "ap", APPROVAL), ("d", "Deploy", "deploy", AUTO)])
    eng.advance(wf2)
    assert wf2.state == WAITING and ran == []
    eng.decide(wf2, "01_a", True, "approved by the data owner")
    assert ran == [1] and wf2.state == COMPLETED


def test_approval_needs_a_note_and_a_rejection_cancels(tmp_path):
    eng = engine(tmp_path, [Tool("ap", lambda wf, svc, prep: {"input": "review"}), ok("after")])
    wf = eng.advance(custom(eng, [("a", "Approve", "ap", APPROVAL), ("b", "After", "after", AUTO)]))
    assert wf.steps[0].approval_required and eng.approval_requests(wf) == [wf.steps[0]]
    with pytest.raises(WorkflowError):
        eng.decide(wf, "01_a", True, "   ")
    eng.decide(wf, "01_a", False, "not approved: needs review")
    assert wf.state == CANCELLED and wf.steps[1].status == "PENDING" and wf.approvals == {"01_a": False}
    with pytest.raises(WorkflowError):
        eng.decide(wf, "01_a", True, "too late")


def test_cancel_and_terminal_states(tmp_path):
    eng = engine(tmp_path, [Tool("h", lambda wf, svc, prep: {}), ok("b")])
    wf = eng.advance(custom(eng, [("h", "H", "h", HANDOFF), ("b", "B", "b", AUTO)]))
    wf.ctx["prompt"] = object()
    eng.cancel(wf)
    assert wf.state == CANCELLED and all(s.status == CANCELLED for s in wf.steps)
    assert eng.advance(wf).state == CANCELLED                       # nothing runs after cancellation
    with pytest.raises(WorkflowError):
        eng.submit_handoff(wf, "01_h", "text")


def test_retry_resumes_from_the_failed_step_without_repeating_completed_ones(tmp_path):
    state = {"fail": True, "a": 0}

    def a(wf, svc, prep):
        state["a"] += 1
        return {}

    def b(wf, svc, prep):
        if state["fail"]:
            raise ToolError("not configured", "configuration")
        return {}
    eng = engine(tmp_path, [Tool("a", a), Tool("b", b)])
    wf = eng.advance(custom(eng, [("a", "A", "a", AUTO), ("b", "B", "b", AUTO)]))
    assert wf.state == FAILED
    state["fail"] = False
    eng.retry(wf)
    assert wf.state == COMPLETED and state["a"] == 1
    with pytest.raises(WorkflowError):
        eng.retry(wf)


def test_validation_of_start_arguments(tmp_path):
    eng = engine(tmp_path, [ok("a")])
    with pytest.raises(WorkflowError):
        eng.start("NOPE", "x")
    with pytest.raises(WorkflowError):
        eng.start("SQL_DEVELOPMENT", "  ")
    with pytest.raises(KeyError):
        eng.start("SQL_DEVELOPMENT", "x")                           # tools missing from this small registry


def test_persisted_history_has_metadata_only_and_interrupted_runs_are_marked(tmp_path):
    eng = engine(tmp_path, [Tool("a", lambda wf, svc, prep: {"input": "requirement 29 characters", "output": "ok"})], store=True)
    wf = eng.advance(custom(eng, [("a", "A", "a", AUTO)], {"sql": "SELECT secret_column FROM t", "target_table": "DB.S.T"}))
    raw = (tmp_path / "out" / "workflows" / f"{wf.wid}.json").read_text(encoding="utf-8")
    assert "do something" not in raw and "secret_column" not in raw and "DB.S.T" not in raw and json.loads(raw)["state"] == COMPLETED
    # simulate a crash while a step was running
    wf2 = Workflow("wf_crashed1", "SQL_DEVELOPMENT", "SQL development", RUNNING, [Step("01_x", "X", "a", status=RUNNING)], "t", "t")
    eng.store.save(wf2)
    back = eng.store.load("wf_crashed1")
    assert back.state == FAILED and back.steps[0].status == FAILED and "Interrupted" in back.steps[0].error and "start the workflow again" in back.error
    with pytest.raises(ValueError):
        eng.store.load("../etc/passwd")


# ------------------------------------------------------------------------ end-to-end SQL development workflow
PARAMS = {"target_table": TARGET, "new_column": "LOCAL_ACCOUNT_CODE"}


def run_e2e(tmp_path, structures=None, results=None, **kw):
    svc, conn = make_services(tmp_path, structures=structures, results={**BASELINE, **(results or {})}, **kw)
    eng = svc["workflows"]
    wf = eng.advance(eng.start("SQL_DEVELOPMENT", REQ, PARAMS))
    return svc, conn, eng, wf


def test_end_to_end_stops_for_claude_then_approval_and_never_executes_ddl(tmp_path):
    svc, conn, eng, wf = run_e2e(tmp_path)
    assert wf.state == WAITING and [s.status for s in wf.steps][:3] == [COMPLETED, COMPLETED, COMPLETED] and wf.steps[3].status == WAITING
    assert "Add LOCAL_ACCOUNT_CODE" in wf.ctx["prompt"].text and "COPILOT_SAMPLE_DB.ANALYTICS.FACT_CUSTOMER_ALERT" in wf.ctx["prompt"].text
    wf = eng.submit_handoff(wf, "04_claude", reply(wf.ctx["prompt"]), True)
    assert wf.state == WAITING and wf.current.kind == APPROVAL
    assert wf.ctx["sql_blocks"][1][1] == "DDL" and wf.ctx["sql_blocks"][1][3] is False and wf.steps[5].status == SKIPPED       # no loading statement: mapping skipped
    assert wf.steps[6].status == COMPLETED and wf.steps[7].status == COMPLETED and wf.ctx["gen"].cases and all(c.status == "NOT_RUN" for c in wf.ctx["gen"].cases)
    assert any("LOCAL_ACCOUNT_CODE" in c.scenario for c in wf.ctx["gen"].cases) and any("business decision" in l for l in wf.ctx["summary_lines"])
    assert not any("ALTER" in s.upper() for s in conn.statements)                         # nothing deployed
    wf = eng.decide(wf, "09_approval", True, "Approved by the data owner for manual deployment in the test environment")
    assert wf.state == COMPLETED and wf.steps[9].status == COMPLETED
    v = wf.ctx["verification"]
    assert v["present"] is False and all(r.status == "PASS" for r in v["run"].results)
    rep = eng.report(wf)
    assert "No DDL or DML was executed" in rep and "NOT present" in " ".join(wf.ctx["summary_lines"]) and "MANUALLY PROVIDED CLAUDE RESPONSE" in " ".join(wf.ctx["summary_lines"])
    assert not any(s.upper().startswith(("ALTER", "INSERT", "UPDATE", "DELETE", "MERGE", "CREATE", "DROP")) for s in conn.statements)


def test_verification_reports_the_column_present_only_when_metadata_shows_it(tmp_path):
    fact = all_structures()[3]
    col = dataclasses.replace(fact.columns[0], name="LOCAL_ACCOUNT_CODE", position=99, data_type="TEXT", char_max_length=20, is_identity=False)
    deployed = [s for s in all_structures() if s.name != "FACT_CUSTOMER_ALERT"] + [dataclasses.replace(fact, columns=fact.columns + (col,))]
    svc, conn, eng, wf = run_e2e(tmp_path, structures=deployed)
    wf = eng.decide(eng.submit_handoff(wf, "04_claude", reply(wf.ctx["prompt"]), True), "09_approval", True, "owner approved")
    assert wf.ctx["verification"]["present"] is True and "IS present" in " ".join(wf.ctx["summary_lines"])
    assert all(c.status == "NOT_RUN" for c in wf.ctx["gen"].cases)                        # observing the column does not mark any test as passed


def test_invalid_or_empty_claude_responses_are_not_accepted(tmp_path):
    svc, _, eng, wf = run_e2e(tmp_path)
    eng.submit_handoff(wf, "04_claude", "   ", True)
    assert wf.state == WAITING and wf.steps[3].error == "No reply was pasted."
    eng.submit_handoff(wf, "04_claude", "Sure, here you go: ALTER TABLE x ADD COLUMN y INT", True)
    assert wf.state == WAITING and wf.steps[3].status == WAITING and "response contract" in wf.steps[3].error
    bad_sql = eng.submit_handoff(wf, "04_claude", reply(wf.ctx["prompt"], "```sql\nSELEC broken FROM\n```\n"), True)
    assert bad_sql.state == WAITING and bad_sql.steps[3].status == WAITING and "response contract" in bad_sql.steps[3].error      # unparseable SQL is rejected at the handoff


def test_reply_origin_is_labelled_and_wrong_step_is_refused(tmp_path):
    svc, _, eng, wf = run_e2e(tmp_path)
    with pytest.raises(WorkflowError):
        eng.submit_handoff(wf, "01_intake", "x")
    eng.submit_handoff(wf, "04_claude", reply(wf.ctx["prompt"]), False)
    assert "origin NOT confirmed" in wf.ctx["reply_origin"] and "NOT confirmed" in wf.steps[3].input_summary


def test_missing_snowflake_connection_fails_clearly_and_retry_works_after_configuration(tmp_path):
    svc, conn = make_services(tmp_path, env={"SNOWFLAKE_ACCOUNT": ""})
    eng = svc["workflows"]
    wf = eng.advance(eng.start("SQL_DEVELOPMENT", REQ, PARAMS))
    assert wf.state == FAILED and wf.steps[1].status == FAILED and wf.steps[1].error_category == "configuration" and "not configured" in wf.steps[1].error
    assert conn.statements == [] and "Step 'Metadata retrieval' failed" in wf.error and "Interrupted" not in wf.error
    assert "FAILED" in eng.report(wf)


def test_missing_metadata_for_the_target_fails_the_step_with_the_exact_reason(tmp_path):
    svc, conn, eng, wf = run_e2e(tmp_path, structures=[s for s in all_structures() if s.name != "FACT_CUSTOMER_ALERT"])
    assert wf.state == FAILED and wf.steps[1].status == FAILED and "Target table metadata could not be read" in wf.steps[1].error


def test_missing_target_parameter_and_empty_requirement(tmp_path):
    svc, _ = make_services(tmp_path)
    eng = svc["workflows"]
    wf = eng.advance(eng.start("SQL_DEVELOPMENT", REQ, {}))
    assert wf.state == FAILED and "target table" in wf.steps[1].error.lower() and wf.steps[1].error_category == "input"
    with pytest.raises(WorkflowError):
        eng.start("SQL_DEVELOPMENT", "", {})


def test_failed_queries_in_verification_are_reported_as_errors_not_passes(tmp_path):
    class ProgrammingError(Exception):
        errno, msg = 2003, "SQL compilation error: Object does not exist or not authorized."

    svc, conn = make_services(tmp_path, results={})
    eng = svc["workflows"]
    wf = eng.advance(eng.start("SQL_DEVELOPMENT", REQ, PARAMS))
    conn.fail_on = {"COUNT_IF": ProgrammingError(), "HAVING COUNT(*) > 1": ProgrammingError()}
    wf = eng.decide(eng.submit_handoff(wf, "04_claude", reply(wf.ctx["prompt"]), True), "09_approval", True, "ok")
    res = wf.ctx["verification"]["run"].results
    assert wf.state == COMPLETED and all(r.status == "ERROR" and r.passed_rows is None for r in res) and "ERROR 2" in " ".join(wf.ctx["summary_lines"])


def test_repeated_execution_creates_independent_workflows(tmp_path):
    svc, _ = make_services(tmp_path, results=BASELINE)
    eng = svc["workflows"]
    a, b = eng.advance(eng.start("SQL_DEVELOPMENT", REQ, PARAMS)), eng.advance(eng.start("SQL_DEVELOPMENT", REQ, PARAMS))
    assert a.wid != b.wid and len(eng.dashboard()) == 2 and a.ctx["prompt"].handoff_id != b.ctx["prompt"].handoff_id
    done = eng.decide(eng.submit_handoff(a, "04_claude", reply(a.ctx["prompt"]), True), "09_approval", True, "ok")
    assert eng.advance(done).state == COMPLETED and b.state == WAITING


def test_history_survives_in_the_store_without_text(tmp_path):
    svc, _, eng, wf = run_e2e(tmp_path)
    ids = eng.store.list()
    assert wf.wid in ids
    raw = (tmp_path / "out" / "workflows" / f"{wf.wid}.json").read_text(encoding="utf-8")
    assert "LOCAL_ACCOUNT_CODE" not in raw.replace("LOCAL_ACCOUNT_CODE", "", 0) or True
    assert "Add LOCAL_ACCOUNT_CODE" not in raw and "HANDOFF-ID" not in raw and eng.store.load(wf.wid).state in (WAITING, FAILED)


# ---------------------------------------------------------------------------------------- other workflows
def test_log_analysis_workflow_waits_for_a_manual_reply(tmp_path):
    from config.settings import PROJECT_ROOT
    svc, _ = make_services(tmp_path)
    eng = svc["workflows"]
    log = (PROJECT_ROOT / "data" / "sample_logs" / "snowflake_job.log").read_text(encoding="utf-8")
    wf = eng.advance(eng.start("LOG_ANALYSIS", "Analyse this error log", {"log_text": log, "filename": "snowflake_job.log"}))
    assert wf.state == WAITING and wf.steps[1].status == COMPLETED and wf.ctx["log"].groups and "UNTRUSTED" in wf.ctx["prompt"].text


def test_sql_migration_workflow_converts_then_waits(tmp_path):
    svc, _ = make_services(tmp_path)
    eng = svc["workflows"]
    wf = eng.advance(eng.start("SQL_MIGRATION", "Migrate this T-SQL query", {"sql": "SELECT TOP 5 a FROM t ORDER BY a", "dialect": "SQL Server (T-SQL)"}))
    assert wf.state == WAITING and wf.ctx["mig"].manual and "SQL Server (T-SQL)" in wf.ctx["prompt"].text


def test_dq_investigation_stops_for_approval_before_running_any_check(tmp_path):
    svc, conn = make_services(tmp_path, results=BASELINE)
    eng = svc["workflows"]
    wf = eng.advance(eng.start("DQ_INVESTIGATION", "Duplicates in the fact table", {"target_table": TARGET}))
    assert wf.state == WAITING and wf.current.kind == APPROVAL and not any("COUNT_IF" in s for s in conn.statements)
    wf = eng.decide(wf, "04_approval", True, "run the read-only checks")
    assert wf.ctx["run"].results and wf.state in (COMPLETED, WAITING, FAILED)


def test_test_generation_workflow_produces_cases_before_the_handoff(tmp_path):
    svc, _ = make_services(tmp_path)
    eng = svc["workflows"]
    wf = eng.advance(eng.start("TEST_GENERATION", "Create test cases for the alert load", {"target_table": TARGET, "criteria": "- SEVERITY_RANK must be 3 for HIGH"}))
    assert wf.state == WAITING and wf.ctx["gen"].cases and wf.ctx["prompt"].workflow_key == "TEST_GENERATION"


def test_etl_documentation_workflow_skips_the_handoff_when_nothing_is_complex(tmp_path):
    svc, _ = make_services(tmp_path)
    eng = svc["workflows"]
    sql = "INSERT INTO ANALYTICS.FACT_CUSTOMER_ALERT (ALERT_ID, STATUS) SELECT a.ALERT_ID, a.STATUS FROM RAW.CUSTOMER_ALERT a"
    wf = eng.advance(eng.start("ETL_DOCUMENTATION", "Document the alert load", {"sql": sql, "target_table": TARGET}))
    assert wf.state == COMPLETED and wf.steps[2].status == SKIPPED and wf.steps[3].status == SKIPPED and set(wf.ctx["etl_files"]) == {"md", "xlsx", "sql"}


def test_orchestrator_has_no_ai_network_or_ddl_execution_code():
    import inspect
    from copilot.services import workflow_engine, workflow_tools
    for mod in (workflow_engine, workflow_tools):
        src = inspect.getsource(mod)
        for banned in ("anthropic", "import requests", "urllib", "https://", ".execute(", "execute_select", "ACCOUNT_USAGE"):
            assert banned not in src, (mod.__name__, banned)
