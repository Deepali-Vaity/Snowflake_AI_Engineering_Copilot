"""Workflow orchestration for the Snowflake AI Engineering Copilot.

The orchestrator COORDINATES existing deterministic Python services and the manual Claude handoff. It has no AI of its own:
  * AUTO steps run deterministic code in their approved scope (parsing, metadata reads, rule generation, read-only SELECT checks);
  * HANDOFF steps stop with state WAITING_FOR_HUMAN until a person pastes a Claude Enterprise reply;
  * APPROVAL steps stop until a person approves or rejects. Nothing here executes DDL or DML; "approval" authorises a person to deploy
    OUTSIDE this application. A tool flagged ``changes_data`` can never run without a recorded approval (and none is registered here).
Persisted history holds metadata only (ids, states, counts, timings): no requirement, SQL, prompt or response text.
"""
from __future__ import annotations

import json
import re
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from copilot.services.audit_service import AuditService
from copilot.utils.helpers import new_id, utc_now_iso
from copilot.utils.redaction import safe_error

MODULE = "orchestrator"
PENDING, RUNNING, WAITING, COMPLETED, FAILED, CANCELLED = "PENDING", "RUNNING", "WAITING_FOR_HUMAN", "COMPLETED", "FAILED", "CANCELLED"
SKIPPED = "SKIPPED"
AUTO, HANDOFF, APPROVAL = "AUTO", "HANDOFF", "APPROVAL"
TRANSIENT = ("connection", "timeout")
TERMINAL = (COMPLETED, FAILED, CANCELLED)
WORKFLOWS = ("SQL_DEVELOPMENT", "SQL_OPTIMIZATION", "ETL_DOCUMENTATION", "DQ_INVESTIGATION", "SQL_MIGRATION", "LOG_ANALYSIS", "TEST_GENERATION")
TITLES = {"SQL_DEVELOPMENT": "SQL development", "SQL_OPTIMIZATION": "SQL optimization", "ETL_DOCUMENTATION": "ETL documentation",
          "DQ_INVESTIGATION": "DQ investigation", "SQL_MIGRATION": "SQL migration", "LOG_ANALYSIS": "Log analysis", "TEST_GENERATION": "Test generation"}


class ChangesDataError(RuntimeError):
    """A data- or schema-changing tool was invoked without an approval."""


class WorkflowError(RuntimeError):
    pass


@dataclass
class Step:
    step_id: str
    name: str
    tool: str
    kind: str = AUTO
    approval_required: bool = False
    status: str = PENDING
    input_summary: str = ""
    output_ref: str = ""
    started_at: str = ""
    ended_at: str = ""
    error: str = ""
    error_category: str = ""
    attempts: int = 0
    note: str = ""            # approver / reviewer note (metadata about the decision, not content)


@dataclass
class Workflow:
    wid: str
    wtype: str
    title: str
    state: str = PENDING
    steps: list = field(default_factory=list)
    created_at: str = ""
    updated_at: str = ""
    error: str = ""
    params: dict = field(default_factory=dict, repr=False)     # in-memory only (may hold requirement/SQL text)
    ctx: dict = field(default_factory=dict, repr=False)        # in-memory only (prompts, structures, results)
    approvals: dict = field(default_factory=dict)              # step_id -> bool

    def step(self, step_id: str) -> Step:
        return next(s for s in self.steps if s.step_id == step_id)

    @property
    def current(self) -> "Step | None":
        return next((s for s in self.steps if s.status not in (COMPLETED, SKIPPED)), None)

    def meta(self) -> dict:
        """Metadata-only view that is safe to persist."""
        return {"wid": self.wid, "wtype": self.wtype, "title": self.title, "state": self.state, "created_at": self.created_at,
                "updated_at": self.updated_at, "error": self.error, "approvals": self.approvals, "steps": [asdict(s) for s in self.steps]}


@dataclass(frozen=True)
class Tool:
    name: str
    fn: object
    description: str = ""
    changes_data: bool = False
    safe_retry: bool = False
    max_retries: int = 0


class ToolRegistry:
    def __init__(self):
        self._t: dict = {}

    def register(self, tool: Tool) -> None:
        if tool.name in self._t:
            raise ValueError(f"Tool {tool.name} is already registered.")
        if tool.changes_data and tool.safe_retry:
            raise ValueError("A tool that changes data can never be retried automatically.")
        self._t[tool.name] = tool

    def get(self, name: str) -> Tool:
        if name not in self._t:
            raise KeyError(f"Unknown tool {name!r}.")
        return self._t[name]

    def names(self) -> list:
        return sorted(self._t)


# step definitions: (id, name, tool, kind, approval_required)
D = lambda *rows: tuple(rows)
DEFINITIONS = {
    "SQL_DEVELOPMENT": D(("intake", "Requirement intake", "intake", AUTO), ("metadata", "Metadata retrieval", "metadata", AUTO), ("sql_prompt", "SQL prompt generation", "sql_prompt", AUTO),
                         ("claude", "Claude manual handoff (SQL)", "await_reply", HANDOFF), ("sql_validation", "SQL validation", "sql_validate", AUTO), ("etl_mapping", "ETL mapping", "etl_map", AUTO),
                         ("dq_checks", "DQ check generation", "dq_generate", AUTO), ("test_generation", "Test generation", "test_generate", AUTO),
                         ("approval", "Human approval to deploy outside this application", "approval", APPROVAL), ("verification", "Read-only verification", "verify", AUTO),
                         ("report", "Final report", "report", AUTO)),
    "SQL_OPTIMIZATION": D(("intake", "Requirement intake", "intake", AUTO), ("analyze", "Structure analysis and metadata", "opt_analyze", AUTO), ("prompt", "Optimization prompt", "opt_prompt", AUTO),
                          ("claude", "Claude manual handoff (optimized SQL)", "await_reply", HANDOFF), ("compare", "Compare original and optimized", "opt_compare", AUTO), ("report", "Final report", "report", AUTO)),
    "ETL_DOCUMENTATION": D(("intake", "Requirement intake", "intake", AUTO), ("prepare", "Parse SQL and read metadata", "etl_prepare", AUTO), ("prompt", "Prompt for complex logic", "etl_prompt", AUTO),
                           ("claude", "Claude manual handoff (explanations)", "await_reply", HANDOFF), ("document", "Generate documentation", "etl_document", AUTO), ("report", "Final report", "report", AUTO)),
    "DQ_INVESTIGATION": D(("intake", "Requirement intake", "intake", AUTO), ("metadata", "Metadata retrieval", "metadata", AUTO), ("rules", "Generate DQ rules", "dq_generate", AUTO),
                          ("approval", "Human approval to run the read-only checks", "approval", APPROVAL), ("run", "Run DQ checks (SELECT only)", "dq_run", AUTO), ("rca", "Derive root-cause candidates", "rca", AUTO),
                          ("prompt", "RCA prompt", "rca_prompt", AUTO), ("claude", "Claude manual handoff (RCA)", "await_reply", HANDOFF), ("report", "Final report", "report", AUTO)),
    "SQL_MIGRATION": D(("intake", "Requirement intake", "intake", AUTO), ("convert", "Transpile with SQLGlot and detect warnings", "mig_convert", AUTO), ("prompt", "Migration prompt", "mig_prompt", AUTO),
                       ("claude", "Claude manual handoff (converted SQL)", "await_reply", HANDOFF), ("validate", "Validate converted SQL", "mig_validate", AUTO), ("report", "Final report", "report", AUTO)),
    "LOG_ANALYSIS": D(("intake", "Requirement intake", "intake", AUTO), ("analyze", "Parse and classify the log", "log_analyze", AUTO), ("prompt", "Log analysis prompt", "log_prompt", AUTO),
                      ("claude", "Claude manual handoff (RCA)", "await_reply", HANDOFF), ("report", "Final report", "report", AUTO)),
    "TEST_GENERATION": D(("intake", "Requirement intake", "intake", AUTO), ("metadata", "Metadata retrieval", "metadata", AUTO), ("generate", "Generate test cases", "test_generate", AUTO),
                         ("prompt", "Test generation prompt", "test_prompt", AUTO), ("claude", "Claude manual handoff (extra cases)", "await_reply", HANDOFF), ("report", "Final report", "report", AUTO)),
}
KEYWORDS = {
    "SQL_DEVELOPMENT": ("add column", "new column", "alter table", "create table", "write sql", "build query", "write a query", "develop", "new field", "add a field", "insert", "select statement", "change request"),
    "SQL_OPTIMIZATION": ("slow", "optimi", "performance", "tune", "tuning", "explain plan", "full scan", "expensive", "cost", "speed up", "run faster"),
    "ETL_DOCUMENTATION": ("document", "documentation", "lineage", "source-to-target", "source to target", "data dictionary", "technical design", "mapping document"),
    "DQ_INVESTIGATION": ("data quality", "duplicate", "nulls", "root cause", "rca", "reconcil", "mismatch", "missing rows", "dq ", "orphan", "bad data"),
    "SQL_MIGRATION": ("migrate", "migration", "oracle", "t-sql", "tsql", "sql server", "mysql", "postgres", "legacy", "convert to snowflake", "modernis", "moderniz"),
    "LOG_ANALYSIS": ("log file", "error log", "stack trace", "failed job", "exception", "log analysis", "error message", "traceback"),
    "TEST_GENERATION": ("test case", "test cases", "test plan", "qa ", "acceptance criteria", "regression test", "test scenarios"),
}


@dataclass(frozen=True)
class Classification:
    wtype: str | None
    scores: dict
    matched: tuple
    reason: str


def classify(text: str) -> Classification:
    """Deterministic keyword classifier. Returns wtype None when nothing matches or two workflows tie: a person must choose."""
    t = f" {(text or '').lower()} "
    scores, matched = {}, {}
    for w, kws in KEYWORDS.items():
        hits = [k for k in kws if k in t]
        if hits:
            scores[w] = sum(2 if " " in k else 1 for k in hits)
            matched[w] = tuple(hits)
    if not scores:
        return Classification(None, {}, (), "No keyword matched; choose the workflow manually.")
    top = max(scores.values())
    best = [w for w, s in scores.items() if s == top]
    if len(best) > 1:
        return Classification(None, scores, tuple(k for w in best for k in matched[w]), f"Tie between {', '.join(best)}; choose the workflow manually.")
    return Classification(best[0], scores, matched[best[0]], f"Keyword rule match ({', '.join(matched[best[0]])}). This is a rule, not AI reasoning; you can override it.")


class WorkflowStore:
    def __init__(self, outputs_dir: Path):
        self.root = Path(outputs_dir) / "workflows"

    def save(self, wf: Workflow) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / f"{wf.wid}.json").write_text(json.dumps(wf.meta(), indent=1), encoding="utf-8")

    def list(self) -> list:
        return sorted((p.stem for p in self.root.glob("wf*.json")), reverse=True) if self.root.exists() else []

    def load(self, wid: str) -> Workflow:
        if not re.fullmatch(r"wf[_-][A-Za-z0-9_-]+", wid or ""):
            raise ValueError("Invalid workflow id.")
        d = json.loads((self.root / f"{wid}.json").read_text(encoding="utf-8"))
        wf = Workflow(d["wid"], d["wtype"], d["title"], d["state"], [Step(**s) for s in d["steps"]], d["created_at"], d["updated_at"], d.get("error", ""),
                      approvals=d.get("approvals", {}))
        if wf.state in (RUNNING, PENDING) or any(s.status == RUNNING for s in wf.steps):
            for s in wf.steps:
                if s.status == RUNNING:
                    s.status, s.error, s.ended_at = FAILED, "Interrupted: the application stopped while this step was running.", utc_now_iso()
            wf.state, wf.error = FAILED, "Interrupted before completion. In-memory context is not persisted, so start the workflow again."
        elif wf.state == WAITING:
            wf.error = "Waiting for a person, but the in-memory context was lost when the application restarted; start the workflow again."
        return wf


class Orchestrator:
    def __init__(self, svc: dict, audit: AuditService, registry: ToolRegistry | None = None, store: WorkflowStore | None = None):
        self.svc, self._audit, self.registry, self.store = svc, audit, registry or ToolRegistry(), store
        self.workflows: dict = {}

    # ------------------------------------------------------------------ bookkeeping
    def _rec(self, wf: Workflow, op: str, status: str, cat: str = "none"):
        self._audit.record(MODULE, f"{wf.wtype.lower()}:{op}"[:60], status, 0, cat)

    def _save(self, wf: Workflow):
        wf.updated_at = utc_now_iso()
        self.workflows[wf.wid] = wf
        if self.store is not None:
            self.store.save(wf)

    def classify(self, text: str) -> Classification:
        return classify(text)

    def start(self, wtype: str, requirement: str, params: dict | None = None) -> Workflow:
        if wtype not in DEFINITIONS:
            raise WorkflowError(f"Unknown workflow {wtype!r}.")
        if not (requirement or "").strip():
            raise WorkflowError("A requirement or task description is required.")
        steps = [Step(f"{i:02d}_{sid}", name, tool, kind, approval_required=(kind == APPROVAL)) for i, (sid, name, tool, kind) in enumerate(DEFINITIONS[wtype], 1)]
        for s in steps:
            self.registry.get(s.tool)                      # fail early if a definition names a missing tool
        wf = Workflow(new_id("wf"), wtype, TITLES.get(wtype, wtype), PENDING, steps, utc_now_iso(), params={**(params or {}), "requirement": requirement})
        self._rec(wf, "start", "SUCCESS")
        self._save(wf)
        return wf

    # ----------------------------------------------------------------------- running
    def advance(self, wf: Workflow) -> Workflow:
        """Run AUTO steps until a person is needed, the workflow finishes, or a step fails."""
        if wf.state in TERMINAL:
            return wf
        wf.state = RUNNING
        while True:
            s = wf.current
            if s is None:
                wf.state = COMPLETED
                self._rec(wf, "completed", "SUCCESS")
                break
            if s.kind in (HANDOFF, APPROVAL):
                if s.status != WAITING:
                    self._run(wf, s, prepare_only=True)
                    if s.status == SKIPPED:
                        continue
                    if s.status == FAILED:
                        wf.state, wf.error = FAILED, f"Step '{s.name}' failed: {s.error}"
                        self._rec(wf, f"failed:{s.step_id}", "FAILURE", s.error_category or "other")
                        break
                wf.state = WAITING
                self._rec(wf, f"waiting:{s.step_id}", "SUCCESS")
                break
            self._run(wf, s)
            if s.status == FAILED:
                wf.state, wf.error = FAILED, f"Step '{s.name}' failed: {s.error}"
                self._rec(wf, f"failed:{s.step_id}", "FAILURE", s.error_category or "other")
                break
        self._save(wf)
        return wf

    def _run(self, wf: Workflow, s: Step, prepare_only: bool = False) -> None:
        tool = self.registry.get(s.tool)
        if tool.changes_data and not any(wf.approvals.get(x.step_id) for x in wf.steps if x.kind == APPROVAL):
            s.status, s.error, s.error_category = FAILED, "Refused: this tool changes data and no approval has been recorded.", "validation"
            raise ChangesDataError(s.error)
        s.status, s.started_at = RUNNING, s.started_at or utc_now_iso()
        limit = 1 + (tool.max_retries if tool.safe_retry else 0)
        for attempt in range(1, limit + 1):
            s.attempts = attempt
            try:
                out = tool.fn(wf, self.svc, prepare_only) or {}
                s.input_summary = out.get("input", s.input_summary)
                s.output_ref = out.get("output", s.output_ref)
                s.note = out.get("note", s.note)
                if prepare_only:
                    s.status, s.ended_at = (SKIPPED, utc_now_iso()) if out.get("skipped") else (WAITING, "")
                    return
                s.status, s.error, s.ended_at = (SKIPPED if out.get("skipped") else COMPLETED), "", utc_now_iso()
                self._rec(wf, f"{s.step_id}", "SUCCESS")
                return
            except Exception as exc:      # noqa: BLE001 - every failure becomes a recorded step error, never a raw traceback in the UI
                cat = getattr(exc, "error_category", "other")
                s.error, s.error_category = getattr(exc, "message", None) or safe_error(exc), cat
                if attempt < limit and cat in TRANSIENT:
                    continue
                s.status, s.ended_at = FAILED, utc_now_iso()
                return

    def submit_handoff(self, wf: Workflow, step_id: str, text: str, origin_confirmed: bool = False) -> Workflow:
        s = wf.step(step_id)
        if wf.state in TERMINAL or s.kind != HANDOFF or s.status != WAITING:
            raise WorkflowError("This step is not waiting for a Claude reply.")
        if not (text or "").strip():
            s.error = "No reply was pasted."
            return wf
        base = self.svc["handoff"].submit_and_validate(wf.ctx["prompt"], text, origin_confirmed)
        s.input_summary = f"reply of {len(text):,} characters; validation {base.status}; origin {'confirmed by the user' if origin_confirmed else 'NOT confirmed'}"
        if base.status in ("INVALID", "MISSING"):
            s.error = "The reply does not follow the response contract: " + "; ".join(i.message for i in base.errors[:2])
            self._rec(wf, f"reply_rejected:{step_id}", "FAILURE", "response_format")
            self._save(wf)
            return wf
        wf.ctx["reply"], wf.ctx["reply_text"], wf.ctx["reply_origin"] = base, text, ("MANUALLY PROVIDED CLAUDE RESPONSE (origin confirmed by the user)" if origin_confirmed
                                                                                    else "MANUALLY PROVIDED CLAUDE RESPONSE (origin NOT confirmed)")
        s.status, s.error, s.ended_at, s.output_ref = COMPLETED, "", utc_now_iso(), f"reply {base.status}"
        self._rec(wf, f"reply:{step_id}", "SUCCESS")
        return self.advance(wf)

    def decide(self, wf: Workflow, step_id: str, approve: bool, note: str = "") -> Workflow:
        s = wf.step(step_id)
        if wf.state in TERMINAL or s.kind != APPROVAL or s.status != WAITING:
            raise WorkflowError("This step is not waiting for an approval.")
        if not note.strip():
            raise WorkflowError("An approval decision needs a note (who approved and on what basis).")
        s.note, s.ended_at = note.strip()[:200], utc_now_iso()
        wf.approvals[step_id] = bool(approve)
        if approve:
            s.status, s.output_ref = COMPLETED, "approved: any deployment is done by a person outside this application"
            self._rec(wf, f"approved:{step_id}", "SUCCESS")
            return self.advance(wf)
        s.status, s.output_ref, wf.state, wf.error = FAILED, "rejected", CANCELLED, "Rejected at an approval checkpoint."
        self._rec(wf, f"rejected:{step_id}", "REJECTED")
        self._save(wf)
        return wf

    def cancel(self, wf: Workflow) -> Workflow:
        if wf.state not in TERMINAL:
            wf.state = CANCELLED
            for s in wf.steps:
                if s.status in (PENDING, WAITING, RUNNING):
                    s.status = CANCELLED
            self._rec(wf, "cancelled", "SUCCESS")
            self._save(wf)
        return wf

    def retry(self, wf: Workflow) -> Workflow:
        """Re-run the FAILED step (any step, after the cause was fixed). Completed steps are not repeated."""
        if wf.state != FAILED:
            raise WorkflowError("Only a failed workflow can be retried.")
        s = next((x for x in wf.steps if x.status == FAILED), None)
        if s is None:
            raise WorkflowError("No failed step to retry.")
        s.status, s.error, s.error_category, wf.error, wf.state = PENDING, "", "", "", PENDING
        return self.advance(wf)

    # ------------------------------------------------------------------------ views
    def dashboard(self) -> list:
        return [{"id": w.wid, "workflow": w.title, "state": w.state, "steps": f"{sum(s.status in (COMPLETED, SKIPPED) for s in w.steps)}/{len(w.steps)}",
                 "failed": sum(s.status == FAILED for s in w.steps), "waiting": sum(s.status == WAITING for s in w.steps), "updated": w.updated_at}
                for w in sorted(self.workflows.values(), key=lambda w: w.created_at, reverse=True)]

    @staticmethod
    def approval_requests(wf: Workflow) -> list:
        return [s for s in wf.steps if s.kind == APPROVAL and s.status == WAITING]

    @staticmethod
    def report(wf: Workflow) -> str:
        L = [f"# Workflow report: {wf.title}", "", f"- Workflow id: {wf.wid}", f"- State: **{wf.state}**", f"- Created: {wf.created_at} UTC | updated {wf.updated_at} UTC",
             "- Claude was NOT connected programmatically. Reasoning steps used manual handoff; every other step is deterministic Python.",
             "- No DDL or DML was executed by this application." + ("" if not wf.error else f"\n- Problem: {wf.error}"), "", "## Steps", "",
             "| # | Step | Tool | Kind | Status | Attempts | Input | Output | Started | Ended | Note / error |", "|---|---|---|---|---|---|---|---|---|---|---|"]
        for i, s in enumerate(wf.steps, 1):
            L.append(f"| {i} | {s.name} | {s.tool} | {s.kind}{' (approval)' if s.approval_required else ''} | {s.status} | {s.attempts} | {s.input_summary} | {s.output_ref} | "
                     f"{s.started_at} | {s.ended_at} | {(s.error or s.note).replace('|', '/')} |")
        for key in ("summary_lines",):
            L += ["", "## Results and provenance", ""] + [f"- {x}" for x in wf.ctx.get(key, [])] if wf.ctx.get(key) else []
        L += ["", "## Not done by the application", "", "- Deploying DDL/DML, running unreviewed SQL, confirming mappings or root causes, and marking tests as passed are human actions."]
        return "\n".join(L) + "\n"
