"""Small, dependency-free helpers."""
from __future__ import annotations

import uuid
from datetime import datetime, timezone


def new_id(prefix: str = "op") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def format_duration_ms(ms) -> str:
    if ms is None:
        return "-"
    if ms < 1000:
        return f"{ms:.0f} ms"
    return f"{ms / 1000:.2f} s"


def truncate(text: str, limit: int = 200) -> str:
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 3)] + "..."
