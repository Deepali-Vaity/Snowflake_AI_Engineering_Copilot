"""Validation of a manually pasted SQL OPTIMIZATION reply.

Beyond the general handoff contract this checks:
  * an optimized SQL block can be identified (and which one);
  * the change log is consistent with what the app detects (changed filters/joins/aggregations that alter results);
  * business constraints, if supplied, are addressed;
  * NO FABRICATED PERFORMANCE: every number inside a performance claim (times, bytes, partitions, percentages, credits)
    must literally appear in the evidence the user supplied in the prompt; execution claims need supplied evidence.
Nothing here executes SQL or contacts any system.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from copilot.services.prompt_builder import HandoffPrompt
from copilot.services.response_validator import (
    SQL_LANGS, STATUS_INVALID, STATUS_MISSING, STATUS_VALID, STATUS_WARNINGS, Issue, ValidationReport,
    parse_markdown, unwrap_outer_fence,
)
from copilot.services.review_validator import find_execution_claims, table_rows
from copilot.services.sql_logic_diff import LogicDiff, canonical_sql, compare_logic
from copilot.services.sql_validator import parse_statements
from sqlglot.errors import SqlglotError

SECTION_NAMES = ("Findings", "Optimized SQL", "Change log", "Equivalence", "Constraint check", "How to measure")
CONFIRM_TAG = "NEEDS CONFIRMATION"

_NUM = r"\d[\d,]*(?:\.\d+)?"
_UNITS = r"(?:%|x\b|×|times\b|ms\b|milliseconds?\b|seconds?\b|secs?\b|s\b|minutes?\b|credits?\b|partitions?\b|gb\b|mb\b|tb\b|bytes\b|rows\b)"
_PERF_PATTERNS = [re.compile(p, re.IGNORECASE) for p in (
    rf"\b{_NUM}\s*%\s*(?:faster|slower|less|fewer|more|lower|higher|reduction|improvement|savings?|cheaper|speed-?up)",
    rf"\b(?:reduces?|reduced|cuts?|improves?|improved|speeds?\s+up|saves?|saving|lowers?|decreases?)\b[^.\n]{{0,80}}?\b{_NUM}\s*{_UNITS}",
    rf"\b{_NUM}\s*(?:x|×)\s*(?:faster|speed-?up|cheaper)",
    rf"\b(?:runs?|takes?|completes?|finishes?)\s+in\s+(?:about\s+|around\s+|~)?{_NUM}\s*(?:ms|s|sec|secs|seconds|minutes?)\b",
    rf"\bscans?\s+(?:only\s+|about\s+|~)?{_NUM}\s*(?:partitions?|bytes|mb|gb|tb|rows)\b",
    rf"\b{_NUM}\s*(?:partitions?|credits?)\s+(?:instead\s+of|vs\.?|versus|fewer|less|saved)\b",
)]
_PERF_SKIP = re.compile(r"\b(not|cannot|can't|never|no\s+way|e\.g\.|for example|for instance)\b", re.IGNORECASE)


_EVIDENCE_LABELS = ("Snowflake EXPLAIN output", "Measured execution evidence", "Observed symptoms")


def _numbers(text: str) -> list:
    return [n.replace(",", "") for n in re.findall(_NUM, text)]


def evidence_text(prompt_text: str) -> str:
    """Only the parts of a generated prompt that carry supplied evidence (EXPLAIN output, measured figures, the user's own
    symptoms). The rest of the prompt is full of incidental numbers (section numbers, dates) that must not count as support."""
    lines, out, i = prompt_text.splitlines(), [], 0
    while i < len(lines):
        if lines[i].startswith("### ") and any(lines[i][4:].startswith(lbl) for lbl in _EVIDENCE_LABELS):
            j = i + 1
            while j < len(lines) and not lines[j].startswith(("### ", "## ")):
                j += 1
            out.append("\n".join(lines[i + 1:j]))
            i = j
        else:
            i += 1
    return "\n".join(out)


def performance_claims(text: str, supplied_text: str) -> tuple:
    """(unsupported, supported): sentences with numeric performance claims. A claim is supported only if EVERY number in
    it appears, as a whole number, in ``supplied_text`` (the evidence the user supplied)."""
    prose, in_fence = [], False
    for line in text.splitlines():
        if line.strip().startswith(("```", "~~~")):
            in_fence = not in_fence
            continue
        if not in_fence:
            prose.append(line)
    evidence_tokens = set(_numbers(supplied_text))
    unsupported, supported = [], []
    for sentence in re.split(r"(?<=[.!?])\s+|\n", " \n".join(prose)):
        s = sentence.strip()
        if not s or len(s) > 400 or _PERF_SKIP.search(s) or not any(p.search(s) for p in _PERF_PATTERNS):
            continue
        nums = _numbers(s)
        (supported if nums and all(n in evidence_tokens for n in nums) else unsupported).append(s[:200])
    return tuple(unsupported[:6]), tuple(supported[:6])


@dataclass(frozen=True)
class OptimizationReply:
    base: ValidationReport
    sections: dict = field(default_factory=dict)         # name -> text
    checks: tuple = ()
    candidates: tuple = ()                                # SQL blocks that may be the optimized query
    optimized_sql: str = ""                               # the chosen one ("" if none could be identified)
    logic: LogicDiff | None = None
    unsupported_performance_claims: tuple = ()
    supported_performance_claims: tuple = ()
    execution_claims: tuple = ()
    confirmations: tuple = ()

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


def split_named_sections(text: str) -> dict:
    parsed = parse_markdown(text)
    heads = sorted(parsed.headings, key=lambda h: h[2])
    lines = text.splitlines()
    out = {}
    for i, (level, title, ln) in enumerate(heads):
        if level < 2:
            continue
        name = next((n for n in SECTION_NAMES if title.strip().lower().startswith(n.lower())), None)
        if not name or name in out:
            continue
        end = next((l2 for lv2, _, l2 in heads[i + 1:] if lv2 <= level), len(lines) + 1)
        out[name] = "\n".join(lines[ln:end - 1])
    return out


class OptimizerReplyValidator:
    def check(self, prompt: HandoffPrompt, original_sql: str, response_text, base: ValidationReport) -> OptimizationReply:
        text = response_text if isinstance(response_text, str) else ""
        if base.status == STATUS_MISSING or not text.strip():
            return OptimizationReply(base=base)
        text, _ = unwrap_outer_fence(text)
        checks: list = []
        add = lambda level, code, msg: checks.append(Issue(level, code, msg))

        sections = split_named_sections(text)
        all_blocks = tuple(b.content.strip("\n") for b in parse_markdown(text).code_blocks
                           if b.lang in SQL_LANGS and b.content.strip())
        sub = parse_markdown(sections["Optimized SQL"]) if "Optimized SQL" in sections else None
        in_section = tuple(b.content.strip("\n") for b in sub.code_blocks if b.lang in SQL_LANGS and b.content.strip()) if sub else ()
        if in_section:
            candidates, chosen = in_section, in_section[0]
            if len(in_section) > 1:
                add("warning", "optimized_multiple", f"The 'Optimized SQL' section has {len(in_section)} SQL blocks; the first is "
                                                     "used. Pick another below if that is wrong.")
        elif len(all_blocks) == 1:
            candidates, chosen = all_blocks, all_blocks[0]
            add("warning", "optimized_heading_missing", "No 'Optimized SQL' section; the only SQL block in the reply is "
                                                        "treated as the optimized query.")
        elif all_blocks:
            candidates, chosen = all_blocks, ""
            add("error", "optimized_ambiguous", f"No 'Optimized SQL' section and {len(all_blocks)} SQL blocks: choose which "
                                                "one is the optimized query.")
        else:
            candidates, chosen = (), ""
            add("error", "optimized_missing", "The reply contains no SQL block with an optimized query.")
        for name in ("Findings", "Change log", "Equivalence", "How to measure"):
            if name not in sections:
                add("warning", "section_missing_opt", f"Section '{name}' is missing from the reply.")

        logic = None
        if chosen:
            logic = compare_logic(original_sql, chosen)
            try:
                same = logic.comparable and canonical_sql(parse_statements(original_sql)[0]) == canonical_sql(parse_statements(chosen)[0])
            except (SqlglotError, IndexError):
                same = False
            if same:
                add("info", "optimized_identical", "The optimized SQL is identical to the original after normalising case, "
                                                    "whitespace and comments.")
            affecting = logic.result_affecting if logic and logic.comparable else []
            if affecting:
                rows = table_rows(sections.get("Change log", ""))
                declared = any(re.fullmatch(r"\**\s*(yes|unsure)\s*\**", c.strip(), re.IGNORECASE) for r in rows for c in r)
                add("info", "logic_changes", f"The application detected {len(affecting)} change(s) that can alter results "
                                             "(see the comparison). Confirm each is intended.")
                if not declared:
                    add("warning", "silent_logic_change",
                        f"The optimized SQL differs from the original in {len(affecting)} way(s) that can change results "
                        f"(for example: {'; '.join(c.text[:90] for c in affecting[:2])}), but the change log does not mark "
                        "any change as altering results (Yes/Unsure).")
        confirmations = tuple(re.sub(r"^[\s\-\*\d\.\)\|]+", "", ln).strip().strip("|").strip()[:300]
                              for ln in text.splitlines() if CONFIRM_TAG.lower() in ln.lower())
        if logic and logic.comparable and logic.result_affecting and not confirmations:
            add("warning", "no_confirmation_requested", f"Result-affecting changes were made but nothing is marked {CONFIRM_TAG}.")

        if "business_constraints" in prompt.supplied_inputs:
            body = sections.get("Constraint check", "")
            if not body.strip() or re.fullmatch(r"\s*no constraints supplied\.?\s*", body, re.IGNORECASE):
                add("warning", "constraint_check_missing", "Business constraints were supplied but the reply has no "
                                                           "'Constraint check' addressing them.")

        unsupported, supported = performance_claims(text, evidence_text(prompt.text))
        if unsupported:
            add("warning", "unsupported_performance_claim",
                f"{len(unsupported)} statement(s) give performance figures that do not appear in the evidence you supplied. "
                "They are not measurements; do not rely on them.")
        if supported:
            add("info", "performance_claims_quote_evidence", f"{len(supported)} performance statement(s) use only figures that appear "
                                                              "in the supplied evidence; verify them against it.")
        claims = tuple(find_execution_claims(text))
        if claims and "measured_evidence" not in prompt.supplied_inputs:
            add("warning", "unsupported_execution_claim", f"The reply claims SQL was run or validated ({len(claims)} statement(s)) "
                                                          "but you supplied no measured results. Claude cannot run SQL.")
        return OptimizationReply(base, sections, tuple(checks), candidates, chosen, logic, unsupported, supported, claims,
                                 confirmations)
