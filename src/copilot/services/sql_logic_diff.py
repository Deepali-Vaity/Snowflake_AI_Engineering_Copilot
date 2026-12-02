"""Structural comparison of two SQL queries: did the corrected SQL change what the query MEANS?

Each query is reduced to a "logic profile" (tables and join kinds, predicates, grouping/aggregates, window
functions, projections, ordering, DISTINCT/LIMIT/set operations) with aliases resolved and identifiers
normalised. Differences are reported in plain language and marked as affecting results or not.

HONEST LIMITS: this is a heuristic. "No logic differences detected" is NOT proof of equivalence (for example it
cannot tell that two different predicates select the same rows), and a reported difference is not proof of a
changed result. Real equivalence evidence comes from running both queries on the data and comparing results.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.normalize_identifiers import normalize_identifiers
from sqlglot.optimizer.scope import traverse_scope

from copilot.services.sql_validator import parse_statements

# Areas whose changes alter WHICH rows/values come back (as opposed to only their order).
RESULT_AREAS = ("tables", "join kind", "filter", "join condition", "grouping", "aggregation", "having", "window",
                "projection", "distinct", "limit", "set operation", "qualify")


@dataclass(frozen=True)
class LogicChange:
    area: str
    kind: str               # added | removed | changed | moved
    before: str = ""
    after: str = ""
    affects_results: bool = True

    @property
    def text(self) -> str:
        if self.kind == "added":
            return f"{self.area}: added `{self.after}`"
        if self.kind == "removed":
            return f"{self.area}: removed `{self.before}`"
        if self.kind == "moved":
            return f"{self.area}: `{self.before}` moved ({self.after})"
        return f"{self.area}: `{self.before}` -> `{self.after}`"


@dataclass(frozen=True)
class LogicDiff:
    comparable: bool                      # both sides parsed as a single statement
    identical_text: bool = False          # same after case/whitespace normalisation
    changes: tuple = ()
    error: str = ""
    note: str = ("Heuristic structural comparison. No detected difference is not proof of equivalence; run both "
                 "queries and compare results.")

    @property
    def result_affecting(self) -> list:
        return [c for c in self.changes if c.affects_results]

    @property
    def summary(self) -> str:
        if not self.comparable:
            return self.error or "Not comparable."
        if self.identical_text:
            return "Identical after normalising case and whitespace."
        n = len(self.result_affecting)
        if not self.changes:
            return "No logic differences detected (formatting, aliases or join syntax only)."
        return f"{n} change(s) that can alter results; {len(self.changes) - n} presentation-only change(s)."


@dataclass(frozen=True)
class _Profile:
    tables: frozenset = frozenset()
    join_kinds: tuple = ()
    inner_preds: frozenset = frozenset()          # WHERE + ON of inner joins (location is irrelevant for inner joins)
    outer_on: frozenset = frozenset()             # (join descriptor, predicate) for non-inner joins
    having: frozenset = frozenset()
    qualify: frozenset = frozenset()
    group_by: frozenset = frozenset()
    aggregates: frozenset = frozenset()
    windows: frozenset = frozenset()
    projections: tuple = ()
    order_by: tuple = ()
    distinct: bool = False
    limit: str = ""
    set_ops: tuple = ()


def strip_comments(tree: exp.Expression) -> exp.Expression:
    """Remove SQL comments from every node (in place). Comments are not logic and must never create differences."""
    for node in tree.walk():
        node.comments = None
    return tree


def canonical_sql(tree: exp.Expression) -> str:
    """Case-, whitespace- and comment-insensitive text of a parsed statement."""
    return normalize_identifiers(strip_comments(tree.copy()), dialect="snowflake").sql(dialect="snowflake")


def _normalise(tree: exp.Expression) -> exp.Expression:
    tree = strip_comments(tree.copy())
    tree = normalize_identifiers(tree, dialect="snowflake")
    # replace column qualifiers (aliases) by the real table name so alias renames are not "changes"
    try:
        for scope in traverse_scope(tree):
            for col in scope.columns:
                if col.table:
                    src = scope.sources.get(col.table)
                    if isinstance(src, exp.Table):
                        col.set("table", exp.to_identifier(src.name))
    except Exception:
        pass
    return tree


def _txt(node) -> str:
    return node.sql(dialect="snowflake") if node is not None else ""


def _conjuncts(cond) -> list:
    if cond is None:
        return []
    out = []
    for part in (cond.flatten() if isinstance(cond, exp.And) else [cond]):
        if isinstance(part, exp.Paren) and isinstance(part.this, exp.And):
            out += _conjuncts(part.this)
            continue
        if isinstance(part, exp.EQ) and isinstance(part.left, exp.Column) and isinstance(part.right, exp.Column):
            a, b = sorted([_txt(part.left), _txt(part.right)])
            out.append(f"{a} = {b}")                      # a = b is the same predicate as b = a
        else:
            out.append(_txt(part))
    return out


def _profile(sql: str) -> _Profile:
    parsed = parse_statements(sql)
    if len(parsed) != 1:
        raise ValueError(f"expected exactly one statement, found {len(parsed)}")
    if not isinstance(parsed[0], exp.Query):
        raise ValueError("only SELECT queries can be compared (found a non-query statement)")
    tree = _normalise(parsed[0])
    ctes = {c.alias_or_name for c in tree.find_all(exp.CTE)}
    tables = frozenset(".".join(p for p in (t.db, t.name) if p) for t in tree.find_all(exp.Table)
                       if t.name and not (not t.db and t.name in ctes))
    join_kinds, inner, outer_on = [], [], []
    for sel in tree.find_all(exp.Select):
        inner += _conjuncts(sel.args.get("where").this if sel.args.get("where") else None)
        for j in sel.args.get("joins") or []:
            side, kind = (j.args.get("side") or "").upper(), (j.args.get("kind") or "").upper()
            label = f"{side or 'INNER'}{' ' + kind if kind and kind != 'INNER' else ''}"
            join_kinds.append(label)
            conds = _conjuncts(j.args.get("on"))
            if side or kind == "CROSS":
                outer_on += [(f"{label} JOIN {_txt(j.this.this if isinstance(j.this, exp.Alias) else j.this)}", c)
                             for c in conds]
            else:
                inner += conds
    projections = []
    for sel in [tree] if isinstance(tree, exp.Select) else tree.find_all(exp.Select):
        for e in sel.expressions:
            alias = e.alias if isinstance(e, exp.Alias) else ""
            core = e.this if isinstance(e, exp.Alias) else e
            projections.append((_txt(core), alias))
        break
    having = [c for s in tree.find_all(exp.Select) for c in _conjuncts(s.args.get("having").this if s.args.get("having") else None)]
    qualify = [c for s in tree.find_all(exp.Select) for c in _conjuncts(s.args.get("qualify").this if s.args.get("qualify") else None)]
    group = [_txt(g) for s in tree.find_all(exp.Select) if s.args.get("group") for g in s.args["group"].expressions]
    aggs = frozenset(_txt(a) for a in tree.find_all(exp.AggFunc) if not a.find_ancestor(exp.Window))
    windows = frozenset(_txt(w) for w in tree.find_all(exp.Window))
    order = [_txt(o) for o in (tree.args.get("order").expressions if tree.args.get("order") else [])]
    limit = _txt(tree.args.get("limit")) if tree.args.get("limit") else ""
    return _Profile(tables, tuple(sorted(join_kinds)), frozenset(inner), frozenset(outer_on), frozenset(having),
                    frozenset(qualify), frozenset(group), aggs, windows, tuple(projections), tuple(order),
                    any(bool(s.args.get("distinct")) for s in tree.find_all(exp.Select)), limit,
                    tuple(sorted(f"{type(n).__name__.upper()}{'' if n.args.get('distinct', True) else ' ALL'}"
                                 for n in tree.find_all(exp.SetOperation))))


def _set_changes(area: str, before: frozenset, after: frozenset, affects: bool = True) -> list:
    return ([LogicChange(area, "removed", before=str(b), affects_results=affects) for b in sorted(map(str, before - after))] +
            [LogicChange(area, "added", after=str(a), affects_results=affects) for a in sorted(map(str, after - before))])


def compare_logic(original: str, corrected: str) -> LogicDiff:
    """Compare two single-statement queries. Never raises: unparsable input gives ``comparable=False``."""
    try:
        a, b = _profile(original), _profile(corrected)
        same_text = canonical_sql(parse_statements(original)[0]) == canonical_sql(parse_statements(corrected)[0])
    except (SqlglotError, ValueError) as exc:
        return LogicDiff(False, error=f"Cannot compare: {str(exc).splitlines()[0][:150]}")
    changes: list = []
    changes += _set_changes("tables", a.tables, b.tables)
    if a.join_kinds != b.join_kinds:
        changes.append(LogicChange("join kind", "changed", ", ".join(a.join_kinds) or "none", ", ".join(b.join_kinds) or "none"))
    removed_inner = {str(x) for x in a.inner_preds - b.inner_preds}
    added_inner = {str(x) for x in b.inner_preds - a.inner_preds}
    removed_outer = {str(c) for _, c in a.outer_on - b.outer_on}
    added_outer = {str(c) for _, c in b.outer_on - a.outer_on}
    moved = (removed_inner & added_outer) | (removed_outer & added_inner)
    for m in sorted(moved):
        changes.append(LogicChange("join condition", "moved", before=m,
                                   after="between WHERE and an outer-join ON: this changes which rows are kept"))
    for kind, preds, area in (("removed", removed_inner - moved, "filter"), ("added", added_inner - moved, "filter")):
        for p in sorted(preds):
            changes.append(LogicChange(area, kind, before=p if kind == "removed" else "", after=p if kind == "added" else ""))
    for (_, c) in sorted(a.outer_on - b.outer_on):
        if str(c) not in moved:
            changes.append(LogicChange("join condition", "removed", before=str(c)))
    for (_, c) in sorted(b.outer_on - a.outer_on):
        if str(c) not in moved:
            changes.append(LogicChange("join condition", "added", after=str(c)))
    changes += _set_changes("having", a.having, b.having)
    changes += _set_changes("qualify", a.qualify, b.qualify)
    changes += _set_changes("grouping", a.group_by, b.group_by)
    changes += _set_changes("aggregation", a.aggregates, b.aggregates)
    changes += _set_changes("window", a.windows, b.windows)
    pa, pb = list(a.projections), list(b.projections)
    if pa != pb:
        if sorted(pa) == sorted(pb):
            changes.append(LogicChange("projection", "changed", "column order", "different order"))
        else:
            for x in pa:
                if x not in pb:
                    changes.append(LogicChange("projection", "removed", before=f"{x[0]}{' AS ' + x[1] if x[1] else ''}"))
            for x in pb:
                if x not in pa:
                    changes.append(LogicChange("projection", "added", after=f"{x[0]}{' AS ' + x[1] if x[1] else ''}"))
    if a.distinct != b.distinct:
        changes.append(LogicChange("distinct", "changed", str(a.distinct), str(b.distinct)))
    if a.limit != b.limit:
        changes.append(LogicChange("limit", "changed", a.limit or "none", b.limit or "none"))
    if a.set_ops != b.set_ops:
        changes.append(LogicChange("set operation", "changed", ", ".join(a.set_ops) or "none", ", ".join(b.set_ops) or "none"))
    if a.order_by != b.order_by:
        changes.append(LogicChange("ordering", "changed", ", ".join(a.order_by) or "none", ", ".join(b.order_by) or "none",
                                   affects_results=False))
    return LogicDiff(True, identical_text=same_text, changes=tuple(changes))
