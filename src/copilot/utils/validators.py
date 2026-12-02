"""Input validators shared by services. No third-party dependencies."""
from __future__ import annotations

import re

# Credential-like patterns. Conservative on purpose: used to keep secrets out of
# prompts that will be pasted into an external UI.
_SECRET_PATTERNS = [
    ("password assignment", re.compile(r"(?i)\b(pass(word|wd)?|pwd)\s*[=:]\s*\S+")),
    ("secret/token/api key assignment",
     re.compile(r"(?i)\b(secret|token|api[_-]?key|access[_-]?key|private[_-]?key)\s*[=:]\s*\S+")),
    ("private key block", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("bearer token", re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-]{20,}")),
    ("AWS access key id", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("JWT", re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{5,}")),
]

_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]*$")


def find_sensitive_patterns(text: str) -> list:
    """Return labels of credential-like patterns found (never the matched text)."""
    if not text:
        return []
    return [label for label, pat in _SECRET_PATTERNS if pat.search(text)]


def is_valid_identifier(name: str) -> bool:
    """Unquoted Snowflake identifier check."""
    return bool(name) and len(name) <= 255 and bool(_IDENT_RE.match(name))


def quote_identifier(name: str) -> str:
    """Double-quote an identifier for safe use in generated metadata SQL."""
    if not name or len(name) > 255 or "\x00" in name:
        raise ValueError("Invalid identifier")
    return '"' + name.replace('"', '""') + '"'


def require_non_empty(value, label: str) -> str:
    if value is None or not str(value).strip():
        raise ValueError(f"{label} must not be empty")
    return str(value).strip()
