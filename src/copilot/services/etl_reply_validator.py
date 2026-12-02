"""Validation of a manually pasted ETL-documentation reply.

On top of the general handoff contract this checks that the reply
  * explains only the target columns that were asked about (no invented columns, none silently skipped);
  * never calls an inferred mapping confirmed / verified / validated;
  * does not claim that SQL was run;
  * surfaces disagreements with the application's inferred mapping and open questions for a person.
Explanations that pass are offered to the documentation as MANUALLY SUPPLIED text, never as verified fact.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from copilot.services.prompt_builder import HandoffPrompt
from copilot.services.response_validator import (
    STATUS_INVALID, STATUS_MISSING, STATUS_VALID, STATUS_WARNINGS, Issue, ValidationReport, parse_markdown, unwrap_outer_fence,
)
from copilot.services.review_validator import find_execution_claims, table_rows

SECTION_NAMES = ("Transformation explanations", "Open questions", "Edge cases and data quality risks", "Disagreements")
CONFIRM_TAG = "NEEDS CONFIRMATION"

_CONFIRMED = re.compile(
    r"\b(mappings?|lineage|source[- ]to[- ]target)\b[^.\n]{0,60}\b(is|are|was|were|has been|have been)\s+(now\s+)?(confirmed|verified|validated|proven)\b"
    r"|\b(confirmed|verified|validated)\s+(source[- ]to[- ]target\s+)?mappings?\b"
    r"|\b(i|we)\s+(have\s+)?(confirmed|verified|validated)\b"
    r"|\bmappings?\s+(confirmed|verified|validated)\b", re.IGNORECASE)
_NEGATION = re.compile(r"\b(not|never|cannot|can't|unconfirmed|un-?verified|needs?|to be|must be|should be|until|before|if|unless)\b", re.IGNORECASE)


@dataclass(frozen=True)
class Explanation:
    target_column: str
    meaning: str
    logic: str
    confidence: str
    needs_confirmation: bool

    @property
    def text(self) -> str:
        parts = [p for p in (self.meaning, self.logic) if p and p.lower() not in ("n/a", "-")]
        return " ".join(parts)


@dataclass(frozen=True)
class EtlReply:
    base: ValidationReport
    sections: dict = field(default_factory=dict)
    checks: tuple = ()
    explanations: dict = field(default_factory=dict)       # TARGET COLUMN -> Explanation
    open_questions: tuple = ()
    disagreements: tuple = ()
    confirmed_claims: tuple = ()
    execution_claims: tuple = ()
    unknown_columns: tuple = ()
    missing_columns: tuple = ()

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


def _split(text: str) -> dict:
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


def _bullets(body: str) -> tuple:
    items = []
    for ln in body.splitlines():
        m = re.match(r"^\s*(?:[-*+]|\d+[.)])\s+(.*\S)", ln)
        if m:
            items.append(m.group(1).strip()[:400])
    return tuple(items)


def _prose(text: str) -> str:
    keep, fence = [], False
    for line in text.splitlines():
        if line.strip().startswith(("```", "~~~")):
            fence = not fence
            continue
        if not fence:
            keep.append(line)
    return "\n".join(keep)


class EtlReplyValidator:
    def check(self, prompt: HandoffPrompt, expected_columns, known_columns, text, base: ValidationReport) -> EtlReply:
        """``expected_columns``: the columns the prompt asked to explain. ``known_columns``: every target column known to the mapping."""
        body = text if isinstance(text, str) else ""
        if base.status == STATUS_MISSING or not body.strip():
            return EtlReply(base=base)
        body, _ = unwrap_outer_fence(body)
        checks: list = []
        add = lambda lvl, code, msg: checks.append(Issue(lvl, code, msg))
        sections = _split(body)
        for name in ("Transformation explanations", "Open questions"):
            if name not in sections:
                add("warning", "section_missing_etl", f"Section '{name}' is missing from the reply.")
        expected = {c.upper() for c in expected_columns}
        known = {c.upper() for c in known_columns}
        explanations, unknown = {}, []
        for cells in table_rows(sections.get("Transformation explanations", "")):
            if len(cells) < 2:
                continue
            col = cells[0].strip("` *").upper()
            if not col or col in ("TARGET COLUMN",):
                continue
            conf = (cells[3] if len(cells) > 3 else "").strip(" *`").title()
            need = (cells[4] if len(cells) > 4 else "").strip(" *`").lower().startswith(("y", "t"))
            explanations[col] = Explanation(col, cells[1], cells[2] if len(cells) > 2 else "", conf, need)
            if col not in known:
                unknown.append(col)
        if unknown:
            add("warning", "unknown_column", "The reply explains column(s) that are not in the target mapping: "
                + ", ".join(unknown) + ". They were ignored; Claude may have invented them.")
            explanations = {k: v for k, v in explanations.items() if k in known}
        stray = [c for c in explanations if expected and c not in expected]
        if stray:
            add("info", "unrequested_column", "Explanations for columns that were not requested: " + ", ".join(stray) + ".")
        missing = sorted(expected - set(explanations))
        if expected and missing and "Transformation explanations" in sections:
            add("warning", "explanation_missing", f"No explanation was given for: {', '.join(missing)}.")
        for e in explanations.values():
            if e.confidence not in ("High", "Medium", "Low"):
                add("info", "confidence_unclear", f"{e.target_column}: confidence '{e.confidence or 'missing'}' is not High, Medium or Low.")
                break

        prose = _prose(body)
        confirmed = []
        for sentence in re.split(r"(?<=[.!?])\s+|\n", prose):
            s = sentence.strip()
            if s and len(s) < 400 and _CONFIRMED.search(s) and not _NEGATION.search(s) and CONFIRM_TAG.lower() not in s.lower():
                confirmed.append(s[:200])
        if confirmed:
            add("warning", "confirmed_mapping_claim", f"{len(confirmed)} statement(s) call a mapping confirmed, verified or validated. "
                "Mappings here are inferred; only a person can confirm them.")
        claims = tuple(find_execution_claims(body))
        if claims:
            add("warning", "unsupported_execution_claim", f"The reply claims SQL was run or validated ({len(claims)} statement(s)). "
                "Claude cannot run SQL and no results were supplied.")
        opens = _bullets(sections.get("Open questions", ""))
        untagged = [q for q in opens if CONFIRM_TAG.lower() not in q.lower()]
        if untagged:
            add("info", "open_question_untagged", f"{len(untagged)} open question(s) are not marked {CONFIRM_TAG}.")
        dis = _bullets(sections.get("Disagreements", ""))
        dis = tuple(d for d in dis if not re.fullmatch(r"(none|n/?a|no disagreements?)\.?", d.strip(), re.IGNORECASE))
        if dis:
            add("info", "disagreements", f"{len(dis)} disagreement(s) with the inferred mapping were reported; review them before accepting either side.")
        return EtlReply(base, sections, tuple(checks), explanations, opens, dis, tuple(confirmed), claims, tuple(unknown), tuple(missing))
