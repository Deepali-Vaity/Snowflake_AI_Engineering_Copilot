"""Parses and validates a manually pasted response. Nothing here executes SQL or contacts any system.

Provenance rule: a pasted response is only ever "manually provided". It is treated as Claude output
only if the user explicitly confirms that origin, and even then the label stays
"MANUALLY PROVIDED CLAUDE RESPONSE" because the application cannot verify it.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field

from copilot.services.handoff_templates import get_template
from copilot.services.prompt_builder import HandoffPrompt
from copilot.services.prompt_service import END_MARKER, HANDOFF_ID_LABEL, RESPONSE_SECTIONS
from copilot.services.sql_validator import CAT_SELECT, validate_sql
from copilot.utils.helpers import utc_now_iso
from copilot.utils.validators import find_sensitive_patterns

LABEL = "MANUALLY PROVIDED CLAUDE RESPONSE"
REVIEW_MARKER = "REVIEW REQUIRED BEFORE EXECUTION"

STATUS_MISSING = "MISSING"
STATUS_INVALID = "INVALID"
STATUS_WARNINGS = "VALID_WITH_WARNINGS"
STATUS_VALID = "VALID"

SQL_LANGS = {"sql", "snowflake", "snowflakesql", "snowflake-sql"}
_ID_RE = re.compile(r"HANDOFF-ID:\s*([A-Za-z0-9_\-]+)")
_OPEN_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})\s*([\w+.\-]*)\s*$")
_HEADING = re.compile(r"^ {0,3}(#{1,6})\s+(.+?)\s*#*\s*$")
_TABLE_SEP = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)+\|?\s*$")


@dataclass(frozen=True)
class CodeBlock:
    lang: str
    content: str
    line: int


@dataclass(frozen=True)
class ParsedMarkdown:
    headings: tuple              # (level, title, line) outside code fences
    code_blocks: tuple
    fences_balanced: bool
    has_table: bool


def parse_markdown(text: str) -> ParsedMarkdown:
    """Fence-aware scan: headings and tables inside code blocks are not structure."""
    headings, blocks, has_table = [], [], False
    fence_char, fence_len, lang, start, buf = None, 0, "", 0, []
    prev = ""
    for no, line in enumerate(text.splitlines(), 1):
        if fence_char is None:
            m = _OPEN_FENCE.match(line)
            if m:
                fence_char, fence_len, lang, start, buf = m.group(1)[0], len(m.group(1)), m.group(2).lower(), no, []
                prev = line
                continue
            h = _HEADING.match(line)
            if h:
                headings.append((len(h.group(1)), h.group(2).strip(), no))
            if _TABLE_SEP.match(line) and "|" in prev:
                has_table = True
        else:
            stripped = line.strip()
            if stripped and set(stripped) == {fence_char} and len(stripped) >= fence_len:
                blocks.append(CodeBlock(lang, "\n".join(buf), start))
                fence_char = None
            else:
                buf.append(line)
        prev = line
    return ParsedMarkdown(tuple(headings), tuple(blocks), fence_char is None, has_table)


_OUTER_OPEN = re.compile(r"^ {0,3}(`{3,}|~{3,})\s*(markdown|md|text|plaintext)?\s*$", re.IGNORECASE)


def unwrap_outer_fence(text: str):
    """If the entire reply is wrapped in ONE code fence (a common copy artefact), return its inside.
    Returns (text, was_unwrapped)."""
    lines = text.strip("\n").splitlines()
    if len(lines) >= 3 and _OUTER_OPEN.match(lines[0]):
        closing = lines[-1].strip()
        if closing and set(closing) <= {"`", "~"}:
            return "\n".join(lines[1:-1]), True
    return text, False


@dataclass(frozen=True)
class Issue:
    level: str       # error | warning | info
    code: str
    message: str


@dataclass(frozen=True)
class SqlBlockReport:
    index: int
    sql: str
    syntax_valid: bool
    statement_count: int
    category: str
    select_only: bool            # exactly one statement and it is a read-only SELECT
    errors: tuple = ()
    has_review_marker: bool = False
    executed: bool = False       # always False: this application never executes pasted SQL


@dataclass(frozen=True)
class ValidationReport:
    handoff_id: str
    workflow_key: str
    status: str
    issues: tuple = ()
    sections: tuple = ()
    sql_blocks: tuple = ()
    has_table: bool = False
    origin_confirmed: bool = False
    response_sha256: str = ""
    chars: int = 0
    validated_at: str = ""
    label: str = LABEL

    @property
    def errors(self) -> list:
        return [i for i in self.issues if i.level == "error"]

    @property
    def warnings(self) -> list:
        return [i for i in self.issues if i.level == "warning"]

    @property
    def has_secret_issue(self) -> bool:
        return any(i.code == "secret" for i in self.issues)

    @property
    def origin_text(self) -> str:
        return ("Origin: the user confirmed this text came from Claude Enterprise (not verifiable by the app)."
                if self.origin_confirmed else
                "Origin: NOT confirmed. Treated as unverified pasted text.")


class ResponseValidator:
    def validate(self, prompt: HandoffPrompt, response_text, origin_confirmed: bool = False) -> ValidationReport:
        text = response_text if isinstance(response_text, str) else ""
        now = utc_now_iso()
        base = dict(handoff_id=prompt.handoff_id, workflow_key=prompt.workflow_key,
                    origin_confirmed=bool(origin_confirmed), validated_at=now, chars=len(text))
        if not text.strip():
            return ValidationReport(status=STATUS_MISSING, issues=(
                Issue("error", "missing", "No response was pasted. Paste the full reply from Claude Enterprise."),),
                **base)

        tpl = get_template(prompt.workflow_key)
        raw_text = text
        text, unwrapped = unwrap_outer_fence(raw_text)     # validate the content; hash/store the raw paste
        parsed = parse_markdown(text)
        issues = []
        if unwrapped:
            issues.append(Issue("info", "outer_fence_removed",
                                "The whole reply was wrapped in one code fence; it was unwrapped for validation "
                                "(the saved copy keeps exactly what you pasted)."))
        if "# CLAUDE HANDOFF REQUEST" in text:
            issues.append(Issue("error", "prompt_echo",
                                "This text is the generated prompt itself, not a reply. Paste it into Claude "
                                "Enterprise, then paste Claude's answer here."))

        ids = _ID_RE.findall(text)
        if not ids:
            issues.append(Issue("error", "handoff_id_missing",
                                f"Missing the '{HANDOFF_ID_LABEL} {prompt.handoff_id}' line."))
        elif prompt.handoff_id not in ids:
            issues.append(Issue("error", "handoff_id_mismatch",
                                "The response carries a different handoff id; it belongs to another request."))

        titles = [t.lower() for lvl, t, _ in parsed.headings if lvl == 2]
        present = []
        for section in RESPONSE_SECTIONS:
            if section.lower() in titles:
                present.append(section)
            else:
                issues.append(Issue("error", "section_missing", f"Missing section '## {section}'."))
        if [s for s in titles if s in [x.lower() for x in RESPONSE_SECTIONS]] != \
                [s.lower() for s in RESPONSE_SECTIONS if s.lower() in titles]:
            issues.append(Issue("warning", "section_order", "Required sections are not in the requested order."))

        if not parsed.fences_balanced:
            issues.append(Issue("error", "unbalanced_fence",
                                "A code block was never closed; the response may be truncated."))
        if END_MARKER not in text:
            issues.append(Issue("error", "end_marker_missing",
                                f"Missing end marker '{END_MARKER}'; the response may be truncated."))

        if find_sensitive_patterns(text):
            issues.append(Issue("error", "secret",
                                "The response contains credential-like text. Remove it before saving; "
                                "it will not be stored."))

        sql_reports = []
        sql_blocks = [b for b in parsed.code_blocks if b.lang in SQL_LANGS]
        for i, block in enumerate(sql_blocks, 1):
            r = validate_sql(block.content)
            marker = REVIEW_MARKER in block.content.upper()
            errors = tuple(r.errors)
            rep = SqlBlockReport(i, block.content.strip("\n"), r.is_valid_syntax, r.statement_count, r.category,
                                 r.is_executable, errors, marker)
            sql_reports.append(rep)
            where = f"SQL block {i} (line {block.line})"
            if not r.is_valid_syntax:
                issues.append(Issue("error", "sql_syntax", f"{where}: {errors[0] if errors else 'invalid SQL'}"))
                continue
            if r.statement_count > 1:
                issues.append(Issue("warning", "sql_multi", f"{where} has {r.statement_count} statements; "
                                    "one statement per block was requested."))
            if r.category != CAT_SELECT and not marker:
                issues.append(Issue("warning", "sql_no_review_marker",
                                    f"{where} is {r.category} but lacks the '-- {REVIEW_MARKER}' comment."))
            if tpl.select_only_sql and r.category != CAT_SELECT:
                issues.append(Issue("warning", "sql_not_select",
                                    f"{where} is not a read-only SELECT but this workflow expects one."))
        if len(sql_reports) < tpl.min_sql_blocks:
            issues.append(Issue("error", "sql_required",
                                f"This workflow requires at least {tpl.min_sql_blocks} ```sql block(s); "
                                f"found {len(sql_reports)}."))
        if tpl.requires_table and not parsed.has_table:
            issues.append(Issue("error", "table_required", "A Markdown table is required but none was found."))
        other = [b for b in parsed.code_blocks if b.lang not in SQL_LANGS and b.lang == "" and
                 re.match(r"(?is)^\s*(select|with|insert|update|delete|merge|create|alter|drop)\b", b.content)]
        if other:
            issues.append(Issue("warning", "untagged_sql",
                                f"{len(other)} untagged code block(s) look like SQL but are not tagged ```sql, "
                                "so they were not validated."))
        if not origin_confirmed:
            issues.append(Issue("warning", "origin_unconfirmed",
                                "Origin not confirmed: this is unverified pasted text."))
        issues.append(Issue("info", "not_executed", "No SQL in this response has been or will be executed "
                            "by this application."))

        status = (STATUS_INVALID if any(i.level == "error" for i in issues) else
                  STATUS_WARNINGS if any(i.level == "warning" for i in issues) else STATUS_VALID)
        return ValidationReport(status=status, issues=tuple(issues), sections=tuple(present),
                                sql_blocks=tuple(sql_reports), has_table=parsed.has_table,
                                response_sha256=hashlib.sha256(raw_text.encode("utf-8")).hexdigest(), **base)
