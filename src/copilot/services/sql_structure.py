"""AST-derived structure of a SQL query (SQLGlot, Snowflake dialect): complexity, joins, subqueries, repeated
expressions, aggregation, window functions, risky patterns, and safe formatting.

Everything here is derived from the SQL text alone. Nothing is measured, and no finding predicts runtime:
"a structurally simpler query is not necessarily faster". Findings say what the structure *may* cost and why;
real performance needs Snowflake execution evidence (see query_history_service).
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field

from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.normalize_identifiers import normalize_identifiers
from sqlglot.optimizer.scope import traverse_scope

from copilot.services.sql_logic_diff import canonical_sql, compare_logic, strip_comments
from copilot.services.sql_validator import parse_statements

PERF_DISCLAIMER = ("A structurally simpler query is not necessarily faster. Performance must be measured using actual "
                   "Snowflake execution evidence.")
MAX_NODES = 20_000

_CMP = (exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE)
_RANKING = {"ROW_NUMBER", "RANK", "DENSE_RANK", "NTILE", "LAG", "LEAD", "FIRST_VALUE", "LAST_VALUE", "NTH_VALUE",
            "PERCENT_RANK", "CUME_DIST"}

# Transparent weights for the complexity index. It is a readability/structure index, NOT a runtime prediction.
COMPLEXITY_WEIGHTS = {"tables": 1.0, "joins": 2.0, "cartesian_joins": 5.0, "subqueries": 3.0, "max_subquery_depth": 3.0,
                      "correlated_subqueries": 4.0, "ctes": 1.0, "window_functions": 3.0, "aggregates": 1.0,
                      "set_operations": 2.0, "case_expressions": 0.5, "predicates": 0.5, "repeated_expressions": 2.0,
                      "select_star": 1.0}
COMPLEXITY_BANDS = ((10, "Low"), (25, "Medium"), (10 ** 9, "High"))


@dataclass(frozen=True)
class JoinInfo:
    kind: str                 # INNER | LEFT | RIGHT | FULL | CROSS | COMMA (implicit)
    table: str
    condition: str            # ON/USING text, or "" when absent
    linked: bool              # a condition (ON/USING, or an equality in WHERE for comma joins) relates it to the query


@dataclass(frozen=True)
class SubqueryInfo:
    kind: str                 # CTE | derived table | IN subquery | EXISTS subquery | scalar subquery
    depth: int                # 1 = directly inside the main query
    correlated: bool
    snippet: str


@dataclass(frozen=True)
class AggregateInfo:
    function: str
    argument: str
    distinct: bool


@dataclass(frozen=True)
class WindowInfo:
    function: str
    partition_by: tuple
    order_by: tuple
    frame: str
    text: str


@dataclass(frozen=True)
class RepeatedExpression:
    text: str
    count: int


@dataclass(frozen=True)
class StructureFinding:
    level: str                # warning | info | error
    check: str
    message: str
    why: str = ""             # why it MAY matter (never a measured claim)


@dataclass(frozen=True)
class StructureReport:
    parse_ok: bool
    error: str = ""
    kind: str = ""
    metrics: dict = field(default_factory=dict)
    complexity_score: float = 0.0
    complexity_label: str = ""
    tables: tuple = ()
    joins: tuple = ()
    subqueries: tuple = ()
    aggregates: tuple = ()
    group_by: tuple = ()
    having: tuple = ()
    windows: tuple = ()
    select_star: tuple = ()
    repeated: tuple = ()
    findings: tuple = ()
    disclaimer: str = PERF_DISCLAIMER

    def findings_of(self, *levels) -> list:
        return [f for f in self.findings if f.level in levels]


def _txt(node) -> str:
    return node.sql(dialect="snowflake") if node is not None else ""


def _fname(fn) -> str:
    """SQL name of a function node (ROW_NUMBER, not the Python class name RowNumber)."""
    if isinstance(fn, exp.Anonymous):
        return str(fn.this).upper()
    try:
        return fn.sql_name().upper()
    except Exception:
        return type(fn).__name__.upper()


def _kind_of(tree) -> str:
    for t, k in ((exp.Insert, "INSERT"), (exp.Update, "UPDATE"), (exp.Delete, "DELETE"), (exp.Merge, "MERGE"),
                 (exp.Create, "CREATE")):
        if isinstance(tree, t):
            return k
    return "SELECT" if isinstance(tree, exp.Query) else "OTHER"


def _normalised_copy(tree):
    return normalize_identifiers(strip_comments(tree.copy()), dialect="snowflake")


# ----------------------------------------------------------------------- pieces
def _joins(tree) -> list:
    out = []
    for sel in tree.find_all(exp.Select):
        where = sel.args.get("where")
        for j in sel.args.get("joins") or []:
            side, kind = (j.args.get("side") or "").upper(), (j.args.get("kind") or "").upper()
            on, using = j.args.get("on"), j.args.get("using")
            target = j.this
            alias = (target.alias_or_name if hasattr(target, "alias_or_name") else "").upper()
            label = "CROSS" if kind == "CROSS" else side or ("INNER" if (on is not None or using) else "COMMA")
            cond = _txt(on) if on is not None else (", ".join(_txt(u) for u in using) if using else "")
            linked = bool(cond)
            if label == "COMMA" and where is not None:
                for eq in where.find_all(exp.EQ):
                    if isinstance(eq.left, exp.Column) and isinstance(eq.right, exp.Column):
                        if alias and alias in {eq.left.table.upper(), eq.right.table.upper()} and \
                                eq.left.table.upper() != eq.right.table.upper():
                            linked, cond = True, _txt(eq)
                            break
            if on is not None and not any(isinstance(e.left, exp.Column) and isinstance(e.right, exp.Column)
                                          for e in on.find_all(exp.EQ)):
                linked = False if label != "COMMA" else linked
            out.append(JoinInfo(label, _txt(target.this if isinstance(target, exp.Alias) else target), cond,
                                linked if label != "CROSS" else False))
    return out


def _is_correlated(scope) -> bool:
    """True when the subquery uses a qualified column that belongs to an ENCLOSING query. (SQLGlot's own flag also
    treats every unqualified column as 'external' when no schema is known, which is wrong.)"""
    own = {a.upper() for a in scope.sources}
    outer, p = set(), scope.parent
    while p is not None:
        outer |= {a.upper() for a in p.sources}
        p = p.parent
    return any(c.table and c.table.upper() not in own and c.table.upper() in outer for c in scope.columns)


def _subqueries(tree) -> list:
    out = []
    try:
        scopes = list(traverse_scope(tree))
    except Exception:
        return out
    for scope in scopes:
        stype = getattr(scope.scope_type, "name", "")
        if stype in ("ROOT", "UNION"):
            continue
        depth, p = 0, scope.parent
        while p is not None:
            if getattr(p.scope_type, "name", "") != "UNION":
                depth += 1
            p = p.parent
        node = scope.expression
        up = node.parent
        while isinstance(up, (exp.Subquery, exp.Paren)):
            up = up.parent
        if stype == "CTE":
            kind = "CTE"
        elif stype == "DERIVED_TABLE":
            kind = "derived table"
        elif isinstance(up, exp.In):
            kind = "IN subquery"
        elif isinstance(up, exp.Exists):
            kind = "EXISTS subquery"
        else:
            kind = "scalar subquery"
        corr = _is_correlated(scope)
        out.append(SubqueryInfo(kind, max(depth, 1), corr, " ".join(_txt(node).split())[:90]))
    return out


def _repeated(tree) -> list:
    counts, size = Counter(), {}
    for n in tree.walk():
        if isinstance(n, (exp.Func, exp.Case, exp.Cast, exp.Add, exp.Sub, exp.Mul, exp.Div, exp.Mod, exp.DPipe,
                          exp.Subquery)) and not isinstance(n, (exp.Window, exp.Star)):
            if n.find(exp.Column) is None and not isinstance(n, exp.Subquery):
                continue                                   # constants such as CURRENT_DATE() are not worth reporting
            nodes = sum(1 for _ in n.walk())
            if nodes >= 4:
                key = " ".join(_txt(n).split())
                counts[key] += 1
                size[key] = nodes
    repeated = [(k, c) for k, c in counts.items() if c >= 2]
    repeated.sort(key=lambda kc: -size[kc[0]])
    kept = []
    for text, c in repeated:
        if any(text in big and c <= bc for big, bc in kept):
            continue                                       # already covered by a larger repeated expression
        kept.append((text, c))
    return [RepeatedExpression(t, c) for t, c in kept[:8]]


def _aggregates(tree) -> list:
    out = []
    for a in tree.find_all(exp.AggFunc, bfs=False):                 # source order, not breadth-first
        if a.find_ancestor(exp.Window) is not None:
            continue
        arg = a.this
        distinct = isinstance(arg, exp.Distinct)
        info = AggregateInfo(_fname(a), _txt(arg.expressions[0] if distinct and arg.expressions else arg), distinct)
        if info not in out:                                         # the same aggregate in SELECT and HAVING is listed once
            out.append(info)
    return out


def _windows(tree) -> list:
    out = []
    for w in tree.find_all(exp.Window, bfs=False):
        fn = w.this
        order = w.args.get("order")
        spec = w.args.get("spec")
        parts = tuple(_txt(p) for p in w.args.get("partition_by") or [])
        orders = tuple(_txt(o) for o in (order.expressions if order else []))
        # Built from the parsed parts: regenerating the whole window would make SQLGlot INJECT an ORDER BY that the
        # user never wrote (it does so for ranking functions).
        text = f"{_txt(fn)} OVER (" + " ".join(x for x in (
            ("PARTITION BY " + ", ".join(parts)) if parts else "", ("ORDER BY " + ", ".join(orders)) if orders else "",
            _txt(spec)) if x) + ")"
        out.append(WindowInfo(_fname(fn), parts, orders, _txt(spec), text))
    return out


def _group_check(tree, add) -> None:
    for sel in tree.find_all(exp.Select):
        group = sel.args.get("group")
        aggs = [a for a in sel.find_all(exp.AggFunc) if a.find_ancestor(exp.Select) is sel and a.find_ancestor(exp.Window) is None]
        if group is None and not aggs:
            continue
        if group is not None and any(group.args.get(k) for k in ("rollup", "cube", "grouping_sets", "all", "totals")):
            continue
        projections = [e.this if isinstance(e, exp.Alias) else e for e in sel.expressions]
        alias_map = {e.alias.upper(): (e.this) for e in sel.expressions if isinstance(e, exp.Alias)}
        keys = set()
        for g in (group.expressions if group is not None else []):
            if isinstance(g, exp.Literal) and not g.is_string and g.name.isdigit() and 0 < int(g.name) <= len(projections):
                g = projections[int(g.name) - 1]                       # GROUP BY 1
            elif isinstance(g, exp.Column) and not g.table and g.name.upper() in alias_map:
                g = alias_map[g.name.upper()]                          # GROUP BY alias
            keys.add(" ".join(_txt(g).split()).upper())
        for p in projections:
            if isinstance(p, exp.Star) or p.find(exp.AggFunc) is not None or p.find(exp.Window) is not None:
                continue
            text = " ".join(_txt(p).split()).upper()
            cols = list(p.find_all(exp.Column))
            if not cols or text in keys or all(" ".join(_txt(c).split()).upper() in keys for c in cols):
                continue
            add("error", "invalid_grouping",
                f"`{_txt(p)}` is neither aggregated nor listed in GROUP BY; Snowflake rejects this query.",
                "A selected column must be aggregated or appear in GROUP BY.")


def _non_sargable(tree, add) -> None:
    seen = set()
    for n in tree.find_all(*_CMP, exp.In, exp.Between, exp.Like, exp.ILike):
        clause = n.find_ancestor(exp.Where, exp.Join, exp.Having)
        if clause is None or isinstance(clause, exp.Having):
            continue
        operands = [n.this] + ([n.args.get("expression")] if n.args.get("expression") is not None else []) \
            + [n.args.get("low"), n.args.get("high")]
        for side in (o for o in operands if o is not None):
            if isinstance(side, (exp.Column, exp.Literal, exp.Null, exp.Boolean, exp.Subquery, exp.Tuple)):
                continue
            if isinstance(side, (exp.Func, exp.Cast, exp.Add, exp.Sub, exp.Mul, exp.Div, exp.DPipe)) \
                    and side.find(exp.Column) is not None and side.find(exp.AggFunc) is None:
                text = " ".join(_txt(n).split())
                if text in seen:
                    continue
                seen.add(text)
                where = "join condition" if isinstance(clause, exp.Join) else "filter"
                add("warning", "non_sargable_predicate",
                    f"The {where} `{text[:110]}` applies a function or expression to a column.",
                    "Wrapping a column can prevent Snowflake from pruning micro-partitions on it; comparing the bare "
                    "column with a range or constant can allow pruning. Whether it matters depends on the data and "
                    "clustering and must be measured.")
                break
        if isinstance(n, (exp.Like, exp.ILike)) and isinstance(n.args.get("expression"), exp.Literal) \
                and n.args["expression"].is_string and n.args["expression"].name.startswith("%"):
            add("info", "leading_wildcard_like", f"`{_txt(n)[:100]}` starts with a wildcard.",
                "A leading wildcard cannot use a range of values to prune; it requires inspecting each value.")


def _cartesian(joins, add) -> None:
    for j in joins:
        if j.kind == "CROSS":
            add("warning", "cartesian_join", f"CROSS JOIN with {j.table}: every row is paired with every row.",
                "The output size is the product of both inputs.")
        elif not j.linked:
            add("error" if j.kind == "COMMA" else "warning", "cartesian_join",
                f"Potential Cartesian product: {j.kind} join with {j.table} has no condition relating it to the rest "
                "of the query.", "The output size can be the product of both inputs.")


def _filters_and_sorts(tree, joins, add) -> None:
    for sel in tree.find_all(exp.Select):
        has_from = sel.args.get("from_") or sel.args.get("from")
        if has_from is None:
            continue
        no_filter = not (sel.args.get("where") or sel.args.get("qualify") or sel.args.get("limit"))
        is_root = sel is tree or sel.parent is tree
        if no_filter and not sel.args.get("having"):
            where_ = "The main query" if is_root else "A subquery"
            add("warning" if is_root else "info", "missing_filter",
                f"{where_} has no WHERE, QUALIFY or LIMIT: it reads every row of its source.",
                "A full read may be intended (for example a complete aggregation). Confirm that it is.")
        order = sel.args.get("order")
        if order is not None and not sel.args.get("limit") and sel is not tree and not is_root:
            add("warning", "order_by_in_subquery", "ORDER BY inside a subquery or CTE without LIMIT.",
                "The sort is usually discarded by the outer query yet still costs work.")
        if sel.args.get("distinct") and (sel.args.get("joins") or []):
            add("info", "distinct_with_join", "SELECT DISTINCT is combined with a join.",
                "DISTINCT can hide duplicate rows produced by the join instead of fixing their cause, and costs a "
                "de-duplication step.")
    if tree.args.get("order") is not None and tree.args.get("limit") is None:
        add("info", "order_by_without_limit", "ORDER BY without LIMIT sorts the entire result.",
            "Fine for reports; costly for large results nobody reads in full.")
    for u in tree.find_all(exp.Union):
        if u.args.get("distinct", True):
            add("info", "union_distinct", "UNION (without ALL) removes duplicates.",
                "If the branches cannot overlap, UNION ALL avoids the de-duplication step; if they can, the result "
                "differs, so confirm intent.")
            break
    for a in tree.find_all(exp.Count):
        if isinstance(a.this, exp.Distinct):
            add("info", "count_distinct", f"`{_txt(a)[:80]}` uses COUNT(DISTINCT ...).",
                "Exact distinct counting is more expensive than plain COUNT; an approximate count is another option "
                "only if exactness is not required.")
            break


def _windows_check(windows, add) -> None:
    specs = Counter((w.partition_by, w.order_by, w.frame) for w in windows)
    for w in windows:
        if w.function in _RANKING and not w.order_by:
            add("warning", "window_without_order",
                f"{w.function}() OVER (...) has no ORDER BY, so its result is not deterministic.",
                "Ranking and offset functions depend on row order.")
        if not w.partition_by and w.function not in ("ROW_NUMBER",) and w.order_by:
            add("info", "window_global", f"{w.function}() OVER (ORDER BY ...) has no PARTITION BY: one global ordering.",
                "A single partition forces all rows through one sort.")
    for spec, n in specs.items():
        if n >= 2 and (spec[0] or spec[1]):
            add("info", "repeated_window_spec", f"The same window specification is used {n} times.",
                "Identical windows over the same rows are candidates to be understood together; whether Snowflake "
                "shares the work must be checked in the plan.")


# ------------------------------------------------------------------------ main
def analyze_structure(sql: str) -> StructureReport:
    if not isinstance(sql, str) or not sql.strip():
        return StructureReport(False, "No SQL provided.")
    try:
        parsed = parse_statements(sql)
    except SqlglotError as exc:
        return StructureReport(False, "Syntax error: " + (str(exc).strip().splitlines() or ["unknown"])[0])
    if not parsed:
        return StructureReport(False, "No SQL statement found (comments only?).")
    if len(parsed) > 1:
        return StructureReport(False, f"{len(parsed)} statements found; analyse one statement at a time.")
    tree = _normalised_copy(parsed[0])
    if _kind_of(tree) == "OTHER":
        return StructureReport(False, f"Not an analysable statement (found {type(tree).__name__}). Only SELECT, INSERT, "
                                      "UPDATE, DELETE, MERGE and CREATE ... AS statements are analysed.")
    if sum(1 for _ in tree.walk()) > MAX_NODES:
        return StructureReport(False, f"The statement is too large to analyse (more than {MAX_NODES:,} AST nodes).")

    findings: list = []
    add = lambda level, check, msg, why="": findings.append(StructureFinding(level, check, msg, why))

    ctes = {c.alias_or_name for c in tree.find_all(exp.CTE)}
    tables = tuple(dict.fromkeys(".".join(p for p in (t.db, t.name) if p) for t in tree.find_all(exp.Table)
                                 if t.name and not (not t.db and t.name in ctes)))
    joins = _joins(tree)
    subs = _subqueries(tree)
    aggs = _aggregates(tree)
    wins = _windows(tree)
    repeated = _repeated(tree)
    stars = []
    for sel in tree.find_all(exp.Select):
        for e in sel.expressions:
            if isinstance(e, exp.Star):
                stars.append("*" if sel is tree or sel.parent is tree else "* (subquery)")
            elif isinstance(e, exp.Column) and isinstance(e.this, exp.Star):
                stars.append(f"{e.table}.*" if e.table else "*")
    group_by = tuple(" ".join(_txt(g).split()) for s in tree.find_all(exp.Select) if s.args.get("group")
                     for g in s.args["group"].expressions)
    having = tuple(" ".join(_txt(h.this).split()) for h in (s.args.get("having") for s in tree.find_all(exp.Select)) if h)

    if stars:
        add("warning" if "*" in stars else "info", "select_star",
            f"SELECT * is used ({', '.join(stars[:4])}).",
            "It reads every column; Snowflake stores data by column, so unneeded columns add scan and transfer work and "
            "make results fragile when the table changes.")
    _cartesian(joins, add)
    if len(joins) >= 4:
        add("info", "many_joins", f"The query joins {len(joins) + 1} sources ({len(joins)} joins).",
            "Many joins increase the chance of row multiplication and of a costly join order; check the plan.")
    for s in subs:
        if s.correlated:
            add("info", "correlated_subquery", f"Correlated {s.kind} (depth {s.depth}): `{s.snippet}`",
                "A correlated subquery depends on the outer row; Snowflake often rewrites it as a join, but check the plan.")
    max_depth = max((s.depth for s in subs), default=0)
    if max_depth >= 3:
        add("warning", "deep_nesting", f"Subqueries are nested {max_depth} levels deep.",
            "Deep nesting is hard to read and review; consider CTEs.")
    for r in repeated:
        add("info", "repeated_expression", f"`{r.text[:110]}` appears {r.count} times.",
            "Repeated expressions are computed repeatedly in the text; computing once in a CTE or subquery can improve "
            "readability and may let the engine reuse the result.")
    _group_check(tree, add)
    _non_sargable(tree, add)
    _filters_and_sorts(tree, joins, add)
    _windows_check(wins, add)
    if aggs and not group_by:
        add("info", "aggregate_without_group", "Aggregates without GROUP BY return a single row.", "")

    predicates = sum(1 for _ in tree.find_all(*_CMP, exp.In, exp.Between, exp.Like, exp.Is))
    metrics = {
        "nodes": sum(1 for _ in tree.walk()), "ast_depth": max((n.depth for n in tree.walk()), default=0),
        "tables": len(tables), "joins": len(joins), "cartesian_joins": sum(1 for j in joins if not j.linked or j.kind == "CROSS"),
        "subqueries": len([s for s in subs if s.kind != "CTE"]), "max_subquery_depth": max_depth,
        "correlated_subqueries": sum(1 for s in subs if s.correlated), "ctes": len(ctes),
        "window_functions": len(wins), "aggregates": len(aggs), "set_operations": sum(1 for _ in tree.find_all(exp.SetOperation)),
        "case_expressions": sum(1 for _ in tree.find_all(exp.Case)), "predicates": predicates,
        "repeated_expressions": len(repeated), "select_star": len(stars),
    }
    score = round(sum(COMPLEXITY_WEIGHTS[k] * metrics[k] for k in COMPLEXITY_WEIGHTS), 1)
    label = next(lbl for limit, lbl in COMPLEXITY_BANDS if score < limit)
    order = {"error": 0, "warning": 1, "info": 2}
    findings.sort(key=lambda f: order[f.level])
    return StructureReport(True, "", _kind_of(tree), metrics, score, label, tables, tuple(joins), tuple(subs), tuple(aggs),
                           group_by, having, tuple(wins), tuple(stars), tuple(repeated), tuple(findings))


def structure_text(report: StructureReport, max_findings: int = 30) -> str:
    """Deterministic text description for a prompt or report. States that it is derived from the SQL text only."""
    if not report.parse_ok:
        return f"Structure not available: {report.error}"
    m = report.metrics
    lines = ["AST-derived structure (computed by this application from the SQL text; nothing here was measured).",
             f"Statement: {report.kind} | complexity index {report.complexity_score} ({report.complexity_label}); the index is a "
             "weighted count of structural features, not a runtime prediction.",
             f"Sources: {', '.join(report.tables) or 'none'}",
             f"Joins ({m['joins']}): " + ("; ".join(f"{j.kind} {j.table}" + (f" ON {j.condition}" if j.condition else " (no condition)")
                                                  for j in report.joins) or "none"),
             f"Subqueries/CTEs: {m['subqueries']} subqueries (max depth {m['max_subquery_depth']}, {m['correlated_subqueries']} "
             f"correlated), {m['ctes']} CTEs",
             f"Aggregation: {len(report.aggregates)} aggregate(s) [" + ", ".join(f"{a.function}({'DISTINCT ' if a.distinct else ''}{a.argument})" for a in report.aggregates[:8])
             + f"]; GROUP BY: {', '.join(report.group_by) or 'none'}; HAVING: {', '.join(report.having) or 'none'}",
             f"Window functions ({len(report.windows)}): " + ("; ".join(w.text[:90] for w in report.windows[:6]) or "none"),
             f"SELECT *: {', '.join(report.select_star) or 'none'}",
             f"Repeated expressions: " + ("; ".join(f"{r.text[:70]} x{r.count}" for r in report.repeated) or "none"),
             f"Structural findings ({len(report.findings)}):"]
    lines += [f"- [{f.level}] {f.check}: {f.message}" for f in report.findings[:max_findings]]
    return "\n".join(lines)


# ----------------------------------------------------------------------- formatting
@dataclass(frozen=True)
class FormattedSql:
    text: str
    ok: bool
    verified: bool | None = None     # structural comparison says nothing changed (heuristic); None = not applicable
    note: str = ""


def format_sql(sql: str) -> FormattedSql:
    """Pretty-print with Snowflake dialect. The result is re-parsed and structurally compared with the input."""
    try:
        parsed = parse_statements(sql)
    except SqlglotError as exc:
        return FormattedSql(sql or "", False, None, "Cannot format: " + (str(exc).splitlines() or ["syntax error"])[0])
    if not parsed:
        return FormattedSql(sql or "", False, None, "Nothing to format.")
    text = ";\n\n".join(p.sql(dialect="snowflake", pretty=True) for p in parsed) + ";"
    note = "Formatting regenerates the SQL: keywords are upper-cased and layout is normalised."
    verified = None
    if len(parsed) == 1 and isinstance(parsed[0], exp.Query):
        d = compare_logic(sql, text)
        verified = bool(d.comparable and not d.changes)
        note += (" A structural comparison found no logic differences (heuristic)." if verified
                 else " WARNING: the structural comparison reports differences; use the original SQL.")
    return FormattedSql(text, True, verified, note)
