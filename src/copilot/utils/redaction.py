"""Redaction and untrusted-text helpers shared by the log analyzer, RCA, prompts and error display.

``redact`` removes credentials, tokens, e-mail addresses and similar values it can DETECT; it cannot guarantee that every
sensitive value is found, so redacted text should still be reviewed before it leaves the machine.
"""
from __future__ import annotations

import re

_PATTERNS = (
    ("private_key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)", re.S)),
    ("authorization", re.compile(r"(?i)\b(authorization\s*[:=]\s*)(?:bearer|basic|token)?\s*[A-Za-z0-9._~+/=-]{8,}")),
    ("bearer", re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{12,}")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")),
    ("aws_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("url_credentials", re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^\s/:@]+:[^\s/@]+@")),
    ("secret_assignment", re.compile(
        r"(?i)\b((?:password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|private[_-]?key|client[_-]?secret|"
        r"passcode|authenticator[_-]?token|session[_-]?token)\s*[=:]\s*)(?:\"[^\"]*\"|'[^']*'|[^\s,;&\"')]+)")),
    ("email", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")),
)
_INJECTION = re.compile(
    r"(?i)(ignore (?:all |any )?(?:previous|prior|above) (?:instructions|rules)|disregard (?:the )?(?:above|previous)|"
    r"you are now\b|system prompt|run (?:the following|this) (?:command|script)|execute (?:the following|this) (?:command|sql)|"
    r"\bsudo\b|rm\s+-rf|powershell\s+-|curl\s+[^|]*\|\s*(?:sh|bash)|drop\s+table|<<\s*END-OF-RESPONSE)")


def redact(text: str) -> tuple:
    """Return ``(clean_text, counts)`` where ``counts`` maps a kind to the number of replacements."""
    counts: dict = {}
    out = text if isinstance(text, str) else ""
    for kind, pat in _PATTERNS:
        def sub(m, kind=kind):
            counts[kind] = counts.get(kind, 0) + 1
            if kind == "url_credentials":
                return m.group(1) + "[REDACTED:credentials]@"
            return f"[REDACTED:{kind}]"
        out = pat.sub(sub, out)
    return out, counts


def redact_text(text: str) -> str:
    return redact(text)[0]


def injection_markers(text: str) -> list:
    """Phrases in UNTRUSTED text that look like instructions to an AI or a shell. Used to warn, never to obey."""
    return sorted({m.group(0).lower()[:60] for m in _INJECTION.finditer(text or "")})


_PATH = re.compile(r"(?:[A-Za-z]:\\|/)(?:[^\s\"'<>|:*?]+[\\/])+[^\s\"'<>|:*?]*")


def safe_error(exc: BaseException, limit: int = 300) -> str:
    """User-facing text for an unexpected exception: class name and a redacted, path-free first line. No traceback."""
    first = (str(exc).strip().splitlines() or [""])[0]
    first = _PATH.sub("<path>", redact_text(first))
    return f"{type(exc).__name__}: {first}"[:limit] if first else type(exc).__name__
