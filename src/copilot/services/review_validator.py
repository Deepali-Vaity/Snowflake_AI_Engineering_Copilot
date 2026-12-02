"""Validation of a manually pasted SQL REVIEW reply (sections A to H).

On top of the general handoff-contract checks (``ResponseValidator``) this enforces the review rules:
  * all of A..H are present; A reproduces the SUPPLIED SQL exactly (the reply must not alter it);
  * issue IDs, severities (Critical/High/Medium/Low/Info) and the change log are consistent;
  * the corrected SQL is compared with the original; any change that can alter results must be declared;
  * validation queries are read-only SELECTs; test cases exist;
  * no claim of execution/validation against Snowflake unless the user supplied actual results;
  * every assumption needing a human decision is surfaced.
Nothing here executes SQL or contacts any system.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from sqlglot.errors import SqlglotError

from copilot.services.handoff_templates import CONFIRM_TAG, REVIEW_LETTERS, REVIEW_SEVERITIES
from copilot.services.prompt_builder import HandoffPrompt
from copilot.services.response_validator import (
    SQL_LANGS, STATUS_INVALID, STATUS_MISSING, STATUS_VALID, STATUS_WARNINGS, Issue, ValidationReport,
    parse_markdown, unwrap_outer_fence,
)
from copilot.services.sql_logic_diff import LogicDiff, canonical_sql, compare_logic
from copilot.services.sql_validator import parse_statements, validate_sql

_LETTER_HEADING = re.compile(r"^([A-H])\s*[\.\):\-]\s*(.*)$")
_ID = re.compile(r"^[A-Za-z]{1,4}-?\d{1,3}$")
_TABLE_SEP = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$")
_SEVERITY_BY_WORD = {s.lower(): s for s in REVIEW_SEVERITIES}

# Statements that sound like the reviewer ran something. Sentences with hedges are skipped (see _claims).
_CLAIM_PATTERNS = [re.compile(p, re.IGNORECASE) for p in (
    r"\b(i|we)\s+(have\s+|'ve\s+)?(ran|run|executed|tested|verified|validated|confirmed)\b",
    r"\b(was|were|has been|have been)\s+(successfully\s+)?(executed|run|tested|validated|verified)\b",
    r"\b(executed|ran|tested|validated|verified)\s+(successfully\s+)?(against|on|in|with)\s+snowflake\b",
    r"\btested\s+and\s+(works|working|verified|confirmed)\b",
    r"\b(this|the)\s+(query|sql|statement)\s+(returns|returned)\s+\d",
    r"\bsnowflake\s+(confirms|confirmed|accepts|accepted|returned)\b",
)]
_HEDGES = re.compile(r"\b(not|cannot|can't|unable|never|should|must|would|could|can be|recommend|before|until|"
                     r"if|once|please|to be|need to|needs to|you|nothing|none|no sql|no queries)\b", re.IGNORECASE)


@dataclass(frozen=True)
class ReviewSection:
    letter: str
    title: str
    text: str
    sql_blocks: tuple = ()
    has_table: bool = False


@dataclass(frozen=True)
class ReviewIssue:
    issue_id: str
    dimension: str = ""
    location: str = ""
    description: str = ""
    severity: str = ""         # canonical severity word, or "" if missing/unknown


@dataclass(frozen=True)
class ReviewReport:
    base: ValidationReport                  # contract validation (id, headings, end marker, SQL syntax, secrets)
    sections: dict = field(default_factory=dict)
    checks: tuple = ()
    issues: tuple = ()
    severity_counts: dict = field(default_factory=dict)
    confirmations: tuple = ()               # assumptions marked NEEDS CONFIRMATION
    original_sql: str = ""                  # the SQL the user supplied
    original_in_reply: str = ""             # what section A contained
    original_matches: bool | None = None
    corrected_sql: str = ""
    validation_queries: tuple = ()
    logic: LogicDiff | None = None
    claims: tuple = ()

    @property
    def all_issues(self) -> list:
        return list(self.base.issues) + list(self.checks)

    @property
    def errors(self) -> list:
        return [i for i in self.all_issues if i.level == "error"]

    @property
    def warnings(self) -> list:
        return [i for i in self.all_issues if i.level == "warning"]

    @property
    def status(self) -> str:
        if self.base.status == STATUS_MISSING:
            return STATUS_MISSING
        return STATUS_INVALID if self.errors else STATUS_WARNINGS if self.warnings else STATUS_VALID

    @property
    def needs_human_confirmation(self) -> bool:
        return bool(self.confirmations) or bool(self.logic and self.logic.result_affecting)


def _norm_sql(sql: str) -> str:
    try:
        stmts = parse_statements(sql)
        if len(stmts) == 1:
            return canonical_sql(stmts[0])          # ignores case, whitespace, comments and a trailing semicolon
    except SqlglotError:
        pass
    return " ".join(sql.replace(";", " ").split()).upper()


def table_rows(text: str) -> list:
    """Rows (list of cell strings) of Markdown tables outside code fences; header and separator rows are skipped."""
    rows, in_fence, header_seen = [], False, False
    for line in text.splitlines():
        if line.strip().startswith(("```", "~~~")):
            in_fence = not in_fence
            continue
        if in_fence or "|" not in line:
            header_seen = False
            continue
        if _TABLE_SEP.match(line):
            header_seen = True
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if header_seen:
            rows.append(cells)
        # the line before the separator is the header; it is not data
    return rows


def split_sections(text: str) -> dict:
    """{letter: ReviewSection} from '### A. Title' style headings (any heading level 2-4), outside code fences."""
    parsed = parse_markdown(text)
    heads = sorted(parsed.headings, key=lambda h: h[2])
    lines = text.splitlines()
    out = {}
    for i, (level, title, line_no) in enumerate(heads):
        m = _LETTER_HEADING.match(title.strip())
        if not m or level < 2:
            continue
        end = len(lines) + 1
        for lvl2, _, ln2 in heads[i + 1:]:
            if lvl2 <= level:              # a deeper heading (#### inside ###) stays part of this section
                end = ln2
                break
        body = "\n".join(lines[line_no:end - 1])
        sub = parse_markdown(body)
        letter = m.group(1)
        if letter not in out:
            out[letter] = ReviewSection(
                letter, m.group(2).strip(), body,
                tuple(b.content.strip("\n") for b in sub.code_blocks if b.lang in SQL_LANGS and b.content.strip()),
                sub.has_table)
    return out


def find_execution_claims(text: str) -> list:
    """Sentences outside code blocks that claim the SQL was run/validated, ignoring hedged or negated ones."""
    prose, in_fence = [], False
    for line in text.splitlines():
        if line.strip().startswith(("```", "~~~")):
            in_fence = not in_fence
            continue
        if not in_fence:
            prose.append(line)
    found = []
    for sentence in re.split(r"(?<=[.!?])\s+|\n", " \n".join(prose)):
        s = sentence.strip()
        if len(s) > 400 or not s or _HEDGES.search(s):
            continue
        if any(p.search(s) for p in _CLAIM_PATTERNS):
            found.append(s[:200])
    return found[:5]


_claims = find_execution_claims          # backwards-compatible alias


class ReviewValidator:
    def review(self, prompt: HandoffPrompt, original_sql: str, response_text, base: ValidationReport) -> ReviewReport:
        text = response_text if isinstance(response_text, str) else ""
        if base.status == STATUS_MISSING or not text.strip():
            return ReviewReport(base=base, original_sql=original_sql)
        text, _ = unwrap_outer_fence(text)
        checks: list = []
        add = lambda level, code, msg: checks.append(Issue(level, code, msg))

        sections = split_sections(text)
        present = [l for l in REVIEW_LETTERS if l in sections]
        for letter in REVIEW_LETTERS:
            if letter not in sections:
                add("error", "review_section_missing", f"Review section {letter} is missing.")
        order = [l for l in re.findall(r"^#{2,4}\s*([A-H])\s*[\.\):\-]", text, re.MULTILINE)]
        if order != sorted(order, key=REVIEW_LETTERS.index) and not any(c.code == "review_section_missing" for c in checks):
            add("warning", "review_section_order", "Sections A to H are not in order.")

        # A. the reply must reproduce the supplied SQL exactly
        a = sections.get("A")
        original_in_reply, matches = "", None
        if a is not None:
            if not a.sql_blocks:
                add("error", "original_missing", "Section A has no ```sql block with the original SQL.")
            else:
                original_in_reply = a.sql_blocks[0]
                matches = _norm_sql(original_in_reply) == _norm_sql(original_sql)
                if not matches:
                    add("error", "original_modified",
                        "Section A does not match the SQL you supplied (after ignoring case and whitespace). The "
                        "reply may have altered your query; compare it before trusting anything else.")

        # B/C/D: issues, severities, explanations
        issues, severity_counts = self._issues(sections, add)

        # E: corrected SQL and the logic comparison
        e = sections.get("E")
        corrected, logic = "", None
        if e is not None:
            if not e.sql_blocks:
                add("error", "corrected_missing", "Section E has no ```sql block with the corrected SQL.")
            else:
                corrected = e.sql_blocks[0]
                if len(e.sql_blocks) > 1:
                    add("warning", "corrected_multiple", "Section E contains several SQL blocks; only the first is "
                                                         "treated as the corrected SQL.")
                logic = compare_logic(original_sql, corrected)
                self._logic_checks(logic, e, sections, add)
                if logic.comparable and not logic.changes and any(i.severity in ("Critical", "High") for i in issues):
                    add("info", "corrected_unchanged", "Critical/High issues are listed but the corrected SQL has no "
                                                       "detected logic difference from the original.")

        # F: assumptions needing a human
        confirmations = self._confirmations(sections.get("F"))

        # G: validation queries; H: test cases
        queries = tuple(sections["G"].sql_blocks) if "G" in sections else ()
        if "G" in sections:
            if not queries and issues:
                add("warning", "no_validation_queries", "Section G has no validation queries although issues were reported.")
            for n, q in enumerate(queries, 1):
                v = validate_sql(q)
                if v.is_valid_syntax and not v.is_executable:
                    add("warning", "validation_query_not_select",
                        f"Validation query {n} is not a single read-only SELECT ({v.errors[0] if v.errors else v.category}).")
        if "H" in sections and not sections["H"].has_table:
            add("warning", "no_test_cases", "Section H has no test-case table.")

        # execution / validation claims
        claims = find_execution_claims(text)
        if claims:
            if "evidence" in prompt.supplied_inputs:
                add("info", "claims_reference_evidence", "The reply makes statements about running or validating SQL. "
                    "You supplied actual results, so check each claim against them.")
            else:
                add("warning", "unsupported_execution_claim",
                    f"The reply claims SQL was run or validated ({len(claims)} statement(s)), but you supplied no actual "
                    f"results. The reviewer cannot run SQL; treat such statements as unverified.")
        return ReviewReport(base, sections, tuple(checks), tuple(issues), severity_counts, confirmations,
                            original_sql, original_in_reply, matches, corrected, queries, logic, tuple(claims))

    # ------------------------------------------------------------------ helpers
    def _issues(self, sections, add):
        b, c, d = sections.get("B"), sections.get("C"), sections.get("D")
        issues = {}
        if b is not None:
            for cells in table_rows(b.text):
                if cells and _ID.match(cells[0]):
                    rest = cells[1:] + [""] * 3
                    issues[cells[0].upper()] = ReviewIssue(cells[0].upper(), rest[0], rest[1], rest[2])
            if not issues and not re.search(r"\bno\s+(issues|problems|findings)\b", b.text, re.IGNORECASE):
                add("warning", "no_issue_table", "Section B has no recognisable issue table (ID | Dimension | "
                                                 "Location | Issue) and does not state that there are no issues.")
        sev, unknown = {}, []
        if c is not None:
            for cells in table_rows(c.text):
                if not cells or not _ID.match(cells[0]):
                    continue
                word = next((_SEVERITY_BY_WORD[x.strip().strip("*").lower()] for x in cells[1:]
                             if x.strip().strip("*").lower() in _SEVERITY_BY_WORD), "")
                if word:
                    sev[cells[0].upper()] = word
                else:
                    unknown.append(f"{cells[0]} ({cells[1] if len(cells) > 1 else '?'})")
        if unknown:
            add("warning", "bad_severity", "Severity must be one of " + ", ".join(REVIEW_SEVERITIES) + "; not recognised for: "
                + ", ".join(unknown[:6]))
        merged = [ReviewIssue(i.issue_id, i.dimension, i.location, i.description, sev.get(i.issue_id, ""))
                  for i in issues.values()]
        if issues and c is not None:
            missing = [i.issue_id for i in merged if not i.severity]
            if missing and not unknown:
                add("warning", "severity_missing", "No severity given for: " + ", ".join(missing[:8]))
            extra = sorted(set(sev) - set(issues))
            if extra:
                add("warning", "issue_id_mismatch", "Severity table lists IDs not present in section B: " + ", ".join(extra[:8]))
        if issues and d is not None:
            absent = [i for i in issues if i not in d.text.upper()]
            if absent:
                add("warning", "issue_id_mismatch", "Section D does not explain: " + ", ".join(absent[:8]))
        counts = {w: sum(1 for i in merged if i.severity == w) for w in REVIEW_SEVERITIES}
        return merged, counts

    def _logic_checks(self, logic: LogicDiff, e: ReviewSection, sections, add):
        if not logic.comparable:
            add("info", "logic_not_comparable", f"The corrected SQL could not be compared with the original: {logic.error}")
            return
        affecting = logic.result_affecting
        if not affecting:
            return
        log_rows = table_rows(e.text)
        declared = any(re.fullmatch(r"\**\s*(yes|unsure)\s*\**", cell.strip(), re.IGNORECASE)
                       for row in log_rows for cell in row)
        add("info", "logic_changes", f"The application detected {len(affecting)} change(s) in the corrected SQL that "
            "can alter results (see the comparison). Confirm each is intended.")
        if not declared:
            examples = "; ".join(c.text[:100] for c in affecting[:2])
            add("warning", "silent_logic_change",
                f"The corrected SQL differs from the original in {len(affecting)} way(s) that can change results, "
                f"for example: {examples}. The change log does not mark any change as altering "
                f"business logic (Yes/Unsure).")
        if not self._confirmations(sections.get("F")):
            add("warning", "no_confirmation_requested",
                f"Result-affecting changes were made but section F lists no assumption marked {CONFIRM_TAG}.")

    @staticmethod
    def _confirmations(f: ReviewSection | None) -> tuple:
        if f is None:
            return ()
        out = []
        for line in f.text.splitlines():
            if CONFIRM_TAG.lower() in line.lower():
                out.append(re.sub(r"^[\s\-\*\d\.\)\|]+", "", line).strip().strip("|").strip()[:300])
        return tuple(out)
