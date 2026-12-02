"""Artifact storage and handoff history (local files under outputs/handoffs/<handoff_id>/).

* ``manifest.json`` exists from prompt creation on and holds ONLY metadata: ids, workflow, timestamps,
  status, hashes, table names, counts. It never holds requirement text, prompt text or response text.
* ``prompt.md``, ``response.md`` and ``sql/block_NN.sql`` are written only when the user presses
  Save Result. Saved SQL files carry a header saying it is manually provided and NOT executed.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path

from copilot.services.prompt_builder import HandoffPrompt
from copilot.services.response_validator import LABEL, ValidationReport
from copilot.utils.helpers import utc_now_iso

ID_RE = re.compile(r"^hand-[0-9a-f]{12}$")

ST_PROMPT = "PROMPT_CREATED"
ST_SUBMITTED = "RESPONSE_SUBMITTED"
ST_VALIDATED = "VALIDATED"
ST_SAVED = "SAVED"


class ArtifactError(ValueError):
    error_category = "io"


@dataclass(frozen=True)
class RemoteSaveResult:
    """Outcome of the optional copy in Snowflake. Failure here never affects the local save."""
    attempted: bool
    ok: bool = False
    target: str = ""
    error_category: str = "none"
    message: str = ""


@dataclass(frozen=True)
class SavedArtifact:
    handoff_id: str
    directory: Path
    files: tuple
    remote: RemoteSaveResult | None = None


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    os.replace(tmp, path)


class ArtifactService:
    def __init__(self, root):
        self.root = Path(root)

    # ----------------------------------------------------------------- paths
    def _dir(self, handoff_id: str) -> Path:
        if not ID_RE.match(handoff_id or ""):
            raise ArtifactError("Invalid handoff id.")
        d = (self.root / handoff_id).resolve()
        if self.root.resolve() not in d.parents:
            raise ArtifactError("Invalid artifact path.")
        return d

    def manifest_path(self, handoff_id: str) -> Path:
        return self._dir(handoff_id) / "manifest.json"

    # -------------------------------------------------------------- manifest
    def load_manifest(self, handoff_id: str) -> dict:
        try:
            return json.loads(self.manifest_path(handoff_id).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ArtifactError(f"No readable manifest for {handoff_id}.") from exc

    def update(self, handoff_id: str, **fields) -> dict:
        manifest = self.load_manifest(handoff_id)
        manifest.update(fields)
        manifest["updated_at"] = utc_now_iso()
        _atomic_write(self.manifest_path(handoff_id), json.dumps(manifest, indent=2, sort_keys=True))
        return manifest

    def register(self, prompt: HandoffPrompt) -> dict:
        """History entry at prompt creation. Metadata only; no prompt or requirement text."""
        manifest = {
            "handoff_id": prompt.handoff_id, "workflow": prompt.workflow_key, "status": ST_PROMPT,
            "created_at": prompt.created_at, "updated_at": prompt.created_at,
            "prompt_sha256": prompt.sha256, "prompt_chars": len(prompt.text),
            "metadata_origin": prompt.metadata_origin, "metadata_tables": list(prompt.metadata_tables),
            "label": LABEL, "origin_confirmed": False, "validation_status": None,
            "response_sha256": None, "response_chars": None, "sql_blocks": 0, "saved_at": None,
            "files": [], "remote_status": "NOT_REQUESTED", "remote_target": "", "remote_error_category": None,
        }
        _atomic_write(self.manifest_path(prompt.handoff_id), json.dumps(manifest, indent=2, sort_keys=True))
        return manifest

    def record_validation(self, report: ValidationReport) -> dict:
        return self.update(report.handoff_id, status=ST_VALIDATED, validation_status=report.status,
                           origin_confirmed=report.origin_confirmed, response_sha256=report.response_sha256,
                           response_chars=report.chars, sql_blocks=len(report.sql_blocks),
                           issue_codes=sorted({i.code for i in report.issues if i.level != "info"}))

    # ------------------------------------------------------------------ save
    def save_result(self, prompt: HandoffPrompt, response_text: str, report: ValidationReport,
                    accepted_with_errors: bool = False) -> SavedArtifact:
        if report.has_secret_issue:
            raise ArtifactError("Response contains credential-like text; it was not saved.")
        if report.errors and not accepted_with_errors:
            raise ArtifactError("Validation reported errors; confirm 'save anyway' to store it.")
        if report.handoff_id != prompt.handoff_id:
            raise ArtifactError("Report and prompt belong to different handoffs.")
        d = self._dir(prompt.handoff_id)
        files = []

        def write(rel: str, text: str):
            _atomic_write(d / rel, text)
            files.append(rel.replace("\\", "/"))

        write("prompt.md", prompt.text)
        write("response.md", response_text)
        for b in report.sql_blocks:
            header = (f"-- {LABEL} (handoff {prompt.handoff_id}, workflow {prompt.workflow_key})\n"
                      f"-- Validation: {report.status}; syntax {'valid' if b.syntax_valid else 'INVALID'}; "
                      f"category {b.category}.\n-- NOT EXECUTED. Review before running anything.\n\n")
            write(f"sql/block_{b.index:02d}.sql", header + b.sql + "\n")
        self.update(prompt.handoff_id, status=ST_SAVED, saved_at=utc_now_iso(), files=files + ["manifest.json"],
                    saved_with_validation_errors=bool(report.errors))
        return SavedArtifact(prompt.handoff_id, d, tuple(files + ["manifest.json"]))

    def read_text(self, handoff_id: str, rel: str) -> str:
        """Read one saved file. Only files listed in the manifest can be read."""
        manifest = self.load_manifest(handoff_id)
        if rel not in manifest.get("files", []):
            raise ArtifactError("That file is not part of this handoff.")
        d = self._dir(handoff_id)
        path = (d / rel).resolve()
        if d not in path.parents:
            raise ArtifactError("Invalid artifact path.")
        try:
            return path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ArtifactError(f"Cannot read {rel}.") from exc

    # --------------------------------------------------------------- history
    def list_history(self, limit: int = 200) -> list:
        """Manifests, newest first. Unreadable or foreign folders are skipped."""
        if not self.root.exists():
            return []
        out = []
        for child in self.root.iterdir():
            if child.is_dir() and ID_RE.match(child.name):
                try:
                    out.append(json.loads((child / "manifest.json").read_text(encoding="utf-8")))
                except (OSError, json.JSONDecodeError):
                    continue
        out.sort(key=lambda m: m.get("created_at", ""), reverse=True)
        return out[:limit]
