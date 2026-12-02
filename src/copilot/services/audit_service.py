"""Append-only JSONL audit log.

Only a fixed, non-sensitive schema is persisted: operation id, module,
timestamp, operation type, status, duration and an error *category*. Free-text
inputs, SQL text, passwords, tokens and exception messages are never stored.
"""
from __future__ import annotations

import json
import threading
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

from copilot.utils.helpers import new_id, utc_now_iso

STATUS_SUCCESS = "SUCCESS"
STATUS_FAILURE = "FAILURE"
STATUS_REJECTED = "REJECTED"
VALID_STATUSES = (STATUS_SUCCESS, STATUS_FAILURE, STATUS_REJECTED)

# Allowed error categories. Anything else is collapsed to "other".
ERROR_CATEGORIES = (
    "none", "validation", "configuration", "connection", "authentication",
    "timeout", "query", "permission", "not_found", "input", "response_format", "io", "other",
)

LOG_FILENAME = "audit_log.jsonl"


@dataclass(frozen=True)
class AuditRecord:
    operation_id: str
    module: str
    timestamp: str
    operation_type: str
    status: str
    duration_ms: float
    error_category: str


class AuditService:
    def __init__(self, audit_dir):
        self.audit_dir = Path(audit_dir)
        self.path = self.audit_dir / LOG_FILENAME
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ write
    def record(self, module: str, operation_type: str, status: str,
               duration_ms: float = 0.0, error_category: str = "none",
               operation_id=None) -> AuditRecord:
        if status not in VALID_STATUSES:
            raise ValueError(f"Invalid status: {status!r}")
        if error_category not in ERROR_CATEGORIES:
            error_category = "other"
        if status == STATUS_SUCCESS:
            error_category = "none"
        rec = AuditRecord(
            operation_id=operation_id or new_id("op"),
            module=str(module)[:64],
            timestamp=utc_now_iso(),
            operation_type=str(operation_type)[:64],
            status=status,
            duration_ms=round(float(duration_ms), 1),
            error_category=error_category,
        )
        line = json.dumps(asdict(rec), ensure_ascii=True)
        with self._lock:
            self.audit_dir.mkdir(parents=True, exist_ok=True)
            with open(self.path, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        return rec

    @contextmanager
    def track(self, module: str, operation_type: str):
        """Time a block and audit it. Exceptions are recorded then re-raised.

        Inside the block, set ``ctx["error_category"]`` / ``ctx["status"]`` to
        report a handled failure without raising.
        """
        ctx = {"status": STATUS_SUCCESS, "error_category": "none",
               "operation_id": new_id("op")}
        start = time.perf_counter()
        try:
            yield ctx
        except Exception as exc:
            category = getattr(exc, "error_category", "other")
            self.record(module, operation_type, STATUS_FAILURE,
                        (time.perf_counter() - start) * 1000, category, ctx["operation_id"])
            raise
        else:
            self.record(module, operation_type, ctx["status"],
                        (time.perf_counter() - start) * 1000, ctx["error_category"],
                        ctx["operation_id"])

    # ------------------------------------------------------------------- read
    def read_all(self) -> list:
        """Return all valid records, oldest first. Corrupt lines are skipped."""
        if not self.path.exists():
            return []
        out = []
        with open(self.path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    d = json.loads(line)
                    out.append(AuditRecord(**d))
                except (json.JSONDecodeError, TypeError):
                    continue
        return out

    def recent(self, limit: int = 10) -> list:
        """Most recent records first."""
        return list(reversed(self.read_all()))[:limit]
