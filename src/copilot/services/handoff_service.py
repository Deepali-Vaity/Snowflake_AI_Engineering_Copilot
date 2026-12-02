"""Claude Handoff Center service: the single entry point the UI (and tests) use.

Flow: create_prompt -> (user pastes into Claude Enterprise by hand) -> submit_and_validate -> save_result.
No AI, network or Snowflake access. Pasted SQL is validated, never executed. Audit records carry only
operation metadata (see AuditService); no requirement, prompt or response text is ever logged.
"""
from __future__ import annotations

import dataclasses
import time

from copilot.services.artifact_service import (
    ArtifactError, ArtifactService, RemoteSaveResult, SavedArtifact,
)
from copilot.services.audit_service import (
    STATUS_FAILURE, STATUS_REJECTED, STATUS_SUCCESS, AuditService,
)
from copilot.services.prompt_builder import HandoffPrompt, MetadataContext, PromptBuilder
from copilot.services.prompt_service import PromptError
from copilot.services.response_validator import (
    STATUS_INVALID, STATUS_MISSING, ResponseValidator, ValidationReport,
)

MODULE = "handoff_center"


class HandoffCenterService:
    def __init__(self, builder: PromptBuilder, validator: ResponseValidator,
                 artifacts: ArtifactService, audit: AuditService, remote_store=None):
        """``remote_store`` is any object with ``save(prompt, response_text, report, manifest,
        accepted_with_errors) -> RemoteSaveResult`` (see SnowflakeArtifactStore). It is optional and is only
        used after a successful local save and an explicit request; this module never imports Snowflake code."""
        self._builder, self._validator, self._artifacts, self._audit = builder, validator, artifacts, audit
        self._remote = remote_store

    @property
    def remote_target(self) -> str:
        """Where the optional remote copy goes ('' when no remote store is configured)."""
        return getattr(self._remote, "target", "") if self._remote is not None else ""

    @property
    def remote_available(self) -> bool:
        return self._remote is not None and bool(getattr(self._remote, "available", True))

    # --------------------------------------------------------------- prompt
    def create_prompt(self, workflow_key: str, inputs: dict, metadata: MetadataContext | None = None,
                      business_context: str | None = None) -> HandoffPrompt:
        start = time.perf_counter()
        try:
            prompt = self._builder.build(workflow_key, inputs, metadata, business_context)
            self._artifacts.register(prompt)
        except PromptError:
            self._audit.record(MODULE, "prompt_creation", STATUS_REJECTED, self._ms(start), "input")
            raise
        except ArtifactError:
            self._audit.record(MODULE, "prompt_creation", STATUS_FAILURE, self._ms(start), "io")
            raise
        self._audit.record(MODULE, "prompt_creation", STATUS_SUCCESS, self._ms(start),
                           operation_id=prompt.handoff_id)
        return prompt

    # ------------------------------------------------------------- response
    def submit_and_validate(self, prompt: HandoffPrompt, response_text, origin_confirmed: bool = False
                            ) -> ValidationReport:
        start = time.perf_counter()
        empty = not (isinstance(response_text, str) and response_text.strip())
        self._audit.record(MODULE, "response_submission", STATUS_REJECTED if empty else STATUS_SUCCESS,
                           self._ms(start), "input" if empty else "none")
        report = self._validator.validate(prompt, response_text, origin_confirmed)
        ok = report.status not in (STATUS_INVALID, STATUS_MISSING)
        self._audit.record(MODULE, "response_validation", STATUS_SUCCESS if ok else STATUS_FAILURE,
                           self._ms(start), "none" if ok else "response_format")
        if report.status != STATUS_MISSING:
            try:
                self._artifacts.record_validation(report)
            except ArtifactError:
                pass  # history is best-effort; validation result is still returned
        return report

    # ----------------------------------------------------------------- save
    def save_result(self, prompt: HandoffPrompt, response_text: str, report: ValidationReport,
                    accepted_with_errors: bool = False, also_remote: bool = False) -> SavedArtifact:
        """Save locally (always first). If ``also_remote`` and a remote store exists, copy there as well.
        A remote failure is reported in ``result.remote`` and audited; it never undoes the local save."""
        start = time.perf_counter()
        try:
            saved = self._artifacts.save_result(prompt, response_text, report, accepted_with_errors)
        except ArtifactError:
            status = STATUS_REJECTED if (report.has_secret_issue or report.errors) else STATUS_FAILURE
            self._audit.record(MODULE, "artifact_generation", status, self._ms(start),
                               "validation" if status == STATUS_REJECTED else "io")
            raise
        self._audit.record(MODULE, "artifact_generation", STATUS_SUCCESS, self._ms(start),
                           operation_id=prompt.handoff_id)
        if not also_remote:
            return saved
        return dataclasses.replace(saved, remote=self._save_remote(prompt, response_text, report,
                                                                   accepted_with_errors))

    def _save_remote(self, prompt, response_text, report, accepted_with_errors) -> RemoteSaveResult:
        start = time.perf_counter()
        if self._remote is None:
            result = RemoteSaveResult(True, False, "", "configuration", "No Snowflake artifact store is configured.")
        else:
            try:
                manifest = self._artifacts.load_manifest(prompt.handoff_id)
                result = self._remote.save(prompt, response_text, report, manifest, accepted_with_errors)
            except Exception as exc:   # the remote copy must never break the (already completed) local save
                result = RemoteSaveResult(True, False, self.remote_target,
                                          getattr(exc, "error_category", "other"), str(exc)[:300])
        self._audit.record(MODULE, "artifact_snowflake_save", STATUS_SUCCESS if result.ok else STATUS_FAILURE,
                           self._ms(start), "none" if result.ok else result.error_category,
                           operation_id=prompt.handoff_id)
        try:
            self._artifacts.update(prompt.handoff_id, remote_status="SAVED" if result.ok else "FAILED",
                                   remote_target=result.target,
                                   remote_error_category=None if result.ok else result.error_category)
        except ArtifactError:
            pass
        return result

    # -------------------------------------------------------------- history
    def history(self, limit: int = 200) -> list:
        return self._artifacts.list_history(limit)

    @staticmethod
    def _ms(start: float) -> float:
        return (time.perf_counter() - start) * 1000
