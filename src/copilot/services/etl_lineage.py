"""ETL structure and column lineage derived from SQL text with SQLGlot (no Snowflake access, no AI).

Given a data-loading statement (INSERT ... SELECT, MERGE, CREATE TABLE/VIEW AS SELECT, or a plain SELECT) this
identifies the referenced tables, aliases, selected columns, joins, filters and the transformation applied to every
output column, and traces each output column back to the base-table columns it uses.

Everything here is INFERRED from the SQL text (plus table metadata when supplied, which is needed to resolve unqualified
columns and ``SELECT *``). When a column cannot be resolved unambiguously the reason is recorded in ``reasons`` and the
mapping layer marks it UNCERTAIN. Nothing is ever described as confirmed.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.scope import Scope, build_scope

from copilot.services.sql_validator import parse_statements

KIND_DIRECT, KIND_RENAME, KIND_CAST, KIND_FUNCTION, KIND_CASE = "DIRECT", "RENAME", "CAST", "FUNCTION", "CASE"
KIND_AGG, KIND_WINDOW, KIND_CONST, KIND_SUBQ, KIND_EXPR, KIND_STAR = (
    "AGGREGATE", "WINDOW", "CONSTANT", "SUBQUERY", "EXPRESSION", "STAR")
PASS_THROUGH = (KIND_DIRECT, KIND_RENAME)

STMT_INSERT, STMT_MERGE, STMT_CTAS, STMT_VIEW, STMT_SELECT, STMT_OTHER = (
    "INSERT", "MERGE", "CREATE TABLE AS SELECT", "CREATE VIEW", "SELECT", "OTHER")
LOAD_KINDS = (STMT_INSERT, STMT_MERGE, STMT_CTAS, STMT_VIEW, STMT_SELECT)
MAX_DEPTH = 8


@dataclass(frozen=True)
class SourceCol:
    table: str            # base table, normalised (DB.SCHEMA.TABLE when metadata resolved it, otherwise as written)
    column: str
    via: str = ""         # CTE / derived-table alias(es) the column travelled through

    @property
    def text(self) -> str:
        return f"{self.table}.{self.column}"


@dataclass(frozen=True)
class OutputColumn:
    position: int
    name: str                       # output / target column name
    expression: str                 # the SQL expression that produces it
    kind: str
    sources: tuple = ()             # SourceCol
    functions: tuple = ()
    reasons: tuple = ()             # why this mapping is uncertain (empty = no doubt found by the parser)
    origin: str = "select"          # select | merge_update | merge_insert
    complex: bool = False           # worth sending to a human / Claude for explanation
    note: str = ""


@dataclass(frozen=True)
class TableUse:
    name: str                       # normalised name
    alias: str
    role: str                       # source | target | cte
    written: str = ""               # as written in the SQL


@dataclass(frozen=True)
class JoinUse:
    kind: str                       # INNER LEFT RIGHT FULL CROSS COMMA LATERAL
    table: str
    alias: str
    condition: str
    linked: bool                    # has an ON / USING condition (or is a CROSS join by intent)
    right_columns: tuple = ()       # columns of the joined table used in equality conditions
    clause: str = "select"


@dataclass(frozen=True)
class FilterUse:
    clause: str                     # WHERE HAVING QUALIFY MERGE ON WHEN MATCHED ...
    text: str


@dataclass
class EtlModel:
    sql: str
    parse_ok: bool = False
    error: str = ""
    kind: str = STMT_OTHER
    target: str = ""                              # as written in the statement ("" when the SQL has none)
    target_columns: tuple = ()                    # explicit column list, if any
    positional: bool = False                      # INSERT without a column list
    tables: tuple = ()
    ctes: tuple = ()
    table_aliases: tuple = ()                     # (alias, table)
    column_aliases: tuple = ()                    # (alias, expression)
    outputs: tuple = ()
    joins: tuple = ()
    filters: tuple = ()
    group_by: tuple = ()
    distinct: bool = False
    union_branches: int = 1
    merge_keys: tuple = ()                        # target-side columns in the MERGE ON condition
    notes: tuple = ()

    @property
    def source_tables(self) -> list:
        return [t.name for t in self.tables if t.role == "source"]

    @property
    def is_load(self) -> bool:
        return self.parse_ok and self.kind in LOAD_KINDS


@dataclass
class EtlScript:
    statements: tuple = ()             # EtlModel for each data-loading statement
    other: tuple = ()                  # (kind, text) of the remaining statements, e.g. TRUNCATE, DELETE
    error: str = ""

    @property
    def parse_ok(self) -> bool:
        return not self.error

    def pick(self, target: str = "") -> "EtlModel | None":
        if not self.statements:
            return None
        if target:
            want = target.upper().split(".")
            for m in self.statements:
                got = m.target.upper().split(".")
                if m.target and got[-len(want):] == want[-len(got):] and got[-1] == want[-1]:
                    return m
        return self.statements[0]


# ------------------------------------------------------------------------------------------------------ catalog
class Catalog:
    """Lookup of real table structures (from Snowflake metadata) by name as written in SQL."""

    def __init__(self, structures=()):
        self._s = list(structures or ())

    def find(self, written: str):
        parts = [p.upper() for p in written.split(".") if p]
        if not parts:
            return None
        hits = [s for s in self._s if [s.database.upper(), s.schema.upper(), s.name.upper()][-len(parts):] == parts]
        return hits[0] if len(hits) == 1 else None

    def normalise(self, written: str) -> str:
        s = self.find(written)
        return s.qualified.upper() if s else written.upper()

    def columns(self, written: str):
        s = self.find(written)
        return [c.name.upper() for c in s.columns] if s else None


# ------------------------------------------------------------------------------------------------------ helpers
def _tname(t: exp.Table) -> str:
    return ".".join(p for p in (t.catalog, t.db, t.name) if p)


_CALL = re.compile(r"^([A-Za-z_][A-Za-z_0-9]*)\s*\(")


def _fn_names(node) -> tuple:
    """Function names as Snowflake users write them (taken from the generated Snowflake SQL, not SQLGlot's class names)."""
    out = []
    for f in node.find_all(exp.Func):
        if isinstance(f, (exp.Column, exp.Literal, exp.Paren, exp.Alias)):
            continue
        if isinstance(f, (exp.Cast, exp.TryCast)):
            n = "TRY_CAST" if isinstance(f, exp.TryCast) else "CAST"
        elif isinstance(f, exp.Case):
            n = "CASE"
        else:
            try:
                m = _CALL.match(f.sql(dialect="snowflake"))
                n = m.group(1) if m else f.sql_name()
            except Exception:      # noqa: BLE001 - a naming quirk must never break parsing
                n = type(f).__name__
            if isinstance(f, exp.Anonymous):
                n = f.name
        n = n.upper()
        if n not in out and n not in ("NOT", "AND", "OR"):
            out.append(n)
    return tuple(out)


def _sql(node) -> str:
    return " ".join(node.sql(dialect="snowflake").split())


def _own_columns(proj: exp.Expression, select_expr) -> tuple:
    """(columns that belong to this select, columns that belong to nested subqueries)."""
    own, nested = [], []
    for c in proj.find_all(exp.Column):
        anc = c.find_ancestor(exp.Select)
        (own if anc is select_expr or anc is None else nested).append(c)
    return own, nested


def _classify(inner: exp.Expression, out_name: str, own_cols: list, nested: list) -> str:
    node = inner
    while isinstance(node, exp.Paren):
        node = node.this
    if isinstance(node, exp.Column) and not isinstance(node.this, exp.Star):
        return KIND_DIRECT if node.name.upper() == out_name.upper() else KIND_RENAME
    if node.find(exp.Window):
        return KIND_WINDOW
    if nested or isinstance(node, (exp.Subquery, exp.Select)) or node.find(exp.Subquery):
        return KIND_SUBQ
    if isinstance(node, exp.AggFunc) or node.find(exp.AggFunc):
        return KIND_AGG
    if isinstance(node, (exp.Cast, exp.TryCast)):
        return KIND_CAST if (own_cols or not isinstance(node.this, exp.Literal)) and own_cols else KIND_CONST
    if isinstance(node, (exp.Case, exp.If)) or node.find(exp.Case) or node.find(exp.If):
        return KIND_CASE
    if not own_cols:
        return KIND_CONST
    if isinstance(node, exp.Func) and not isinstance(node, exp.Paren):
        return KIND_FUNCTION
    if node.find(exp.Func):
        return KIND_FUNCTION
    return KIND_EXPR


class _MScope:
    """Minimal stand-in for a sqlglot Scope (used for MERGE, whose source is not a plain SELECT scope)."""

    def __init__(self, sources, expression=None):
        self.sources, self.parent, self.expression = sources, None, expression


# ------------------------------------------------------------------------------------------------------ resolver
class _Resolver:
    def __init__(self, catalog: Catalog):
        self.cat = catalog

    # does this source expose a column called `name`? True / False / None (unknown)
    def has_column(self, src, name: str):
        if isinstance(src, exp.Table):
            cols = self.cat.columns(_tname(src))
            return None if cols is None else name.upper() in cols
        outs = self.output_names(src)
        return None if outs is None else name.upper() in outs

    def output_names(self, scope):
        sel = getattr(scope, "expression", None)
        if isinstance(sel, exp.Subquery):
            sel = sel.this
        if isinstance(sel, exp.Union):
            while isinstance(sel, exp.Union):
                sel = sel.left
        if not isinstance(sel, exp.Select):
            return None
        names = []
        for p in sel.expressions:
            if isinstance(p, exp.Star) or (isinstance(p, exp.Column) and isinstance(p.this, exp.Star)):
                return None
            names.append(p.alias_or_name.upper())
        return names

    def _lookup(self, sources: dict, alias: str):
        for k, v in sources.items():
            if str(k).upper() == alias.upper():
                return k, v
        return None, None

    def _walk_up(self, scope, alias: str):
        sc = scope
        while sc is not None:
            k, v = self._lookup(sc.sources, alias)
            if v is not None:
                return sc, k, v
            sc = getattr(sc, "parent", None)
        return None, None, None

    def resolve(self, col: exp.Column, scope, depth: int = 0, via: str = ""):
        """-> (list[SourceCol], list[str] reasons)"""
        name = col.name.upper()
        qual = col.table
        if depth > MAX_DEPTH:
            return [], [f"lineage of {name} is nested more than {MAX_DEPTH} levels deep and was not traced further"]
        if qual:
            sc, k, src = self._walk_up(scope, qual)
            if src is None:
                return [], [f"alias {qual.upper()} used by {name} was not found in the FROM clause"]
            return self._from_source(src, k, name, depth, via, sc)
        cands, unknown = [], []
        for k, v in scope.sources.items():
            h = self.has_column(v, name)
            (cands if h is True else unknown if h is None else []).append((k, v))
        if len(cands) == 1 and not unknown:
            return self._from_source(cands[0][1], cands[0][0], name, depth, via, scope)
        if len(cands) == 1:
            res, rs = self._from_source(cands[0][1], cands[0][0], name, depth, via, scope)
            return res, rs + [f"unqualified column {name}: also possible in {', '.join(str(k).upper() for k, _ in unknown)} "
                              "(no metadata loaded for it)"]
        if len(cands) > 1:
            res = []
            for k, v in cands:
                r, _ = self._from_source(v, k, name, depth, via, scope)
                res += r
            return res, [f"unqualified column {name} exists in several tables ({', '.join(str(k).upper() for k, _ in cands)}); "
                         "the SQL is ambiguous or relies on a single match"]
        if len(scope.sources) == 1:
            k, v = next(iter(scope.sources.items()))
            res, rs = self._from_source(v, k, name, depth, via, scope)
            return res, rs + [f"column {name} was assumed to come from {str(k).upper()} (not confirmed by metadata)"]
        if unknown:
            return [], [f"unqualified column {name} could not be assigned to a table (no metadata for "
                        f"{', '.join(str(k).upper() for k, _ in unknown)})"]
        return [], [f"unqualified column {name} was not found in any loaded table"]

    def _from_source(self, src, alias, name: str, depth: int, via: str, scope):
        if isinstance(src, exp.Table):
            written = _tname(src)
            reasons = []
            cols = self.cat.columns(written)
            if cols is not None and name not in cols:
                reasons.append(f"column {name} was not found in the metadata of {written.upper()}")
            return [SourceCol(self.cat.normalise(written), name, via)], reasons
        # CTE / derived table / MERGE source: find the projection that produces `name` and trace through it
        sel = getattr(src, "expression", None)
        if isinstance(sel, exp.Subquery):
            sel = sel.this
        branches = [sel]
        if isinstance(sel, exp.Union):
            branches = []
            stack = [sel]
            while stack:
                n = stack.pop(0)
                (stack.extend([n.left, n.right]) if isinstance(n, exp.Union) else branches.append(n))
        res, reasons = [], []
        sub_scopes = list(getattr(src, "set_operation_scopes", None) or []) if isinstance(sel, exp.Union) else [src]
        tag = f"{via}>{str(alias).upper()}" if via else str(alias).upper()
        for br, sc in zip(branches, sub_scopes or [src] * len(branches)):
            if not isinstance(br, exp.Select):
                reasons.append(f"{str(alias).upper()} is not a plain SELECT; column {name} not traced")
                continue
            proj = next((p for p in br.expressions if p.alias_or_name.upper() == name.upper()
                         and not isinstance(p, exp.Star)), None)
            if proj is None:
                if any(isinstance(p, exp.Star) or (isinstance(p, exp.Column) and isinstance(p.this, exp.Star)) for p in br.expressions):
                    r, rs = self.resolve(exp.column(name), sc, depth + 1, tag)
                    res += r
                    reasons += rs
                else:
                    reasons.append(f"column {name} is not produced by {str(alias).upper()}")
                continue
            own, nested = _own_columns(proj, br)
            if nested:
                reasons.append(f"{name} in {str(alias).upper()} is computed with a subquery")
            for c in own:
                if isinstance(c.this, exp.Star):
                    continue
                r, rs = self.resolve(c, sc, depth + 1, tag)
                res += r
                reasons += rs
        seen, uniq = set(), []
        for s in res:
            if (s.table, s.column) not in seen:
                seen.add((s.table, s.column))
                uniq.append(s)
        return uniq, list(dict.fromkeys(reasons))


# ------------------------------------------------------------------------------------------------------ analysis
def _leaf_scopes(scope) -> list:
    if isinstance(scope.expression, exp.Union):
        out = []
        for s in scope.set_operation_scopes:
            out += _leaf_scopes(s)
        return out
    return [scope]


def _equality_cols(on: exp.Expression, alias: str) -> tuple:
    cols = []
    if on is None:
        return ()
    for eq in on.find_all(exp.EQ):
        for side in (eq.left, eq.right):
            if isinstance(side, exp.Column) and side.table.upper() == alias.upper() and side.name.upper() not in cols:
                cols.append(side.name.upper())
    return tuple(cols)


def _joins_of(sel: exp.Select, cat: Catalog, clause: str = "select") -> list:
    out = []
    for j in sel.args.get("joins") or []:
        this = j.this
        if isinstance(this, exp.Table):
            table, alias = cat.normalise(_tname(this)), (this.alias or this.name).upper()
        elif isinstance(this, exp.Lateral) or this.find(exp.Lateral):
            table, alias = "LATERAL " + _sql(this)[:60], (this.alias or "").upper()
        else:
            table, alias = "(subquery)", (this.alias or "").upper()
        on, using = j.args.get("on"), j.args.get("using")
        side, kind = (j.side or "").upper(), (j.kind or "").upper()
        if isinstance(this, exp.Lateral) or "LATERAL" in table:
            k = "LATERAL"
        elif kind == "CROSS":
            k = "CROSS"
        elif on is None and using is None and not side and not kind:
            k = "COMMA"
        elif side in ("LEFT", "RIGHT", "FULL"):
            k = side
        else:
            k = "INNER" if (on is not None or using is not None) else (kind or "JOIN")
        cond = _sql(on) if on is not None else (f"USING ({', '.join(i.name for i in using)})" if using else "")
        out.append(JoinUse(k, table, alias, cond, linked=bool(cond) or k in ("CROSS", "LATERAL"),
                           right_columns=_equality_cols(on, alias) if on is not None else
                           tuple(i.name.upper() for i in (using or [])), clause=clause))
    return out


def _filters_of(sel: exp.Select) -> list:
    out = []
    for key, label in (("where", "WHERE"), ("having", "HAVING"), ("qualify", "QUALIFY")):
        node = sel.args.get(key)
        if node is not None:
            out.append(FilterUse(label, _sql(node.this)))
    return out


def _is_complex(expr_text: str, kind: str, functions: tuple, sources: tuple) -> bool:
    return (kind in (KIND_CASE, KIND_WINDOW, KIND_SUBQ, KIND_AGG) or len(functions) >= 3 or len(expr_text) > 160
            or len({s.table for s in sources}) >= 3)


def _build_output(position, name, proj, inner, scope_expr, resolver, scope, origin="select", extra_reasons=()) -> OutputColumn:
    own, nested = _own_columns(inner, scope_expr)
    reasons = list(extra_reasons)
    sources, seen = [], set()
    for c in own:
        if isinstance(c.this, exp.Star):
            continue
        res, rs = resolver.resolve(c, scope)
        reasons += rs
        for s in res:
            if (s.table, s.column) not in seen:
                seen.add((s.table, s.column))
                sources.append(s)
    for c in nested:                       # columns inside scalar subqueries: report, but do not trust
        if c.table and any(str(k).upper() == c.table.upper() for k in scope.sources):
            res, _ = resolver.resolve(c, scope)
            for s in res:
                if (s.table, s.column) not in seen:
                    seen.add((s.table, s.column))
                    sources.append(s)
    kind = _classify(inner, name, own, nested)
    if nested or kind == KIND_SUBQ:
        reasons.append("value comes from a subquery; its lineage is only partly traced")
    fns = _fn_names(inner)
    if kind == KIND_CASE and "CASE" in fns and "IFF" in fns and isinstance(inner, exp.Case):
        fns = tuple(f for f in fns if f != "IFF")      # SQLGlot models a simple CASE with IF nodes internally
    text = _sql(inner)
    return OutputColumn(position, name.upper(), text, kind, tuple(sources), fns, tuple(dict.fromkeys(reasons)), origin,
                        _is_complex(text, kind, fns, tuple(sources)))


def _star_outputs(resolver: _Resolver, scope, proj, start_pos: int, written_extra=()) -> list:
    """Expand ``*`` / ``t.*`` using metadata; if the columns are unknown return one uncertain STAR output."""
    qual = proj.table if isinstance(proj, exp.Column) else ""
    srcs = [(k, v) for k, v in scope.sources.items() if not qual or str(k).upper() == qual.upper()]
    out, pos = [], start_pos
    for k, v in srcs:
        if isinstance(v, exp.Table):
            cols = resolver.cat.columns(_tname(v))
            if cols is None:
                out.append(OutputColumn(pos, f"{str(k).upper()}.*", f"{str(k).upper()}.*", KIND_STAR,
                                        (), (), (f"SELECT * over {_tname(v).upper()}: no metadata, so the columns are unknown",)))
                pos += 1
                continue
            for c in cols:
                out.append(OutputColumn(pos, c, f"{str(k).upper()}.{c}", KIND_DIRECT,
                                        (SourceCol(resolver.cat.normalise(_tname(v)), c),), (),
                                        ("expanded from SELECT * using the metadata read at generation time",), note="star"))
                pos += 1
        else:
            names = resolver.output_names(v)
            if names is None:
                out.append(OutputColumn(pos, f"{str(k).upper()}.*", f"{str(k).upper()}.*", KIND_STAR, (), (),
                                        (f"SELECT * over {str(k).upper()} whose columns could not be determined",)))
                pos += 1
                continue
            for n in names:
                res, rs = resolver._from_source(v, k, n, 0, "", scope)
                out.append(OutputColumn(pos, n, f"{str(k).upper()}.{n}", KIND_DIRECT, tuple(res), (),
                                        tuple(rs) + ("expanded from SELECT *",), note="star"))
                pos += 1
    return out


def _analyse_select(sel_root, resolver: _Resolver, cat: Catalog, ctes: list) -> dict:
    scope = build_scope(sel_root)
    if scope is None:
        raise SqlglotError("could not build a scope for the SELECT")
    leaves = _leaf_scopes(scope)
    first = leaves[0]
    sel = first.expression
    outputs, pos = [], 1
    for proj in sel.expressions:
        is_star = isinstance(proj, exp.Star) or (isinstance(proj, exp.Column) and isinstance(proj.this, exp.Star))
        if is_star:
            ex = _star_outputs(resolver, first, proj, pos)
            outputs += ex
            pos += len(ex)
            continue
        inner = proj.this if isinstance(proj, exp.Alias) else proj
        name = proj.alias_or_name or f"EXPR_{pos}"
        extra = () if proj.alias_or_name else ("unnamed expression: Snowflake names it by its text, so match it by position",)
        outputs.append(_build_output(pos, name, proj, inner, sel, resolver, first, extra_reasons=extra))
        pos += 1
    # further UNION branches contribute additional sources to the same output position
    if len(leaves) > 1:
        merged = list(outputs)
        for bi, leaf in enumerate(leaves[1:], 2):
            bsel = leaf.expression
            if len(bsel.expressions) != len(sel.expressions):
                for i, o in enumerate(merged):
                    merged[i] = OutputColumn(**{**o.__dict__, "reasons": o.reasons + (
                        f"UNION branch {bi} has a different number of columns",)})
                continue
            for i, proj in enumerate(bsel.expressions):
                inner = proj.this if isinstance(proj, exp.Alias) else proj
                extra_out = _build_output(i + 1, merged[i].name, proj, inner, bsel, resolver, leaf)
                known = {(s.table, s.column) for s in merged[i].sources}
                srcs = merged[i].sources + tuple(s for s in extra_out.sources if (s.table, s.column) not in known)
                merged[i] = OutputColumn(**{**merged[i].__dict__, "sources": srcs,
                                            "expression": merged[i].expression + f"  |  UNION branch {bi}: {extra_out.expression}",
                                            "reasons": merged[i].reasons + extra_out.reasons +
                                            (f"combined from {len(leaves)} UNION branches",), "complex": True})
        outputs = merged
    tables, aliases, joins, filters = [], [], [], []
    seen_t = set()
    for leaf in leaves:
        for k, v in leaf.sources.items():
            if isinstance(v, exp.Table):
                n = cat.normalise(_tname(v))
                al = str(k).upper()
                aliases.append((al, n))
                if (n, al) not in seen_t:
                    seen_t.add((n, al))
                    tables.append(TableUse(n, al, "source", _tname(v)))
        s = leaf.expression
        joins += _joins_of(s, cat)
        filters += _filters_of(s)
    group = tuple(_sql(g) for g in (sel.args.get("group").expressions if sel.args.get("group") else []))
    col_aliases = tuple((p.alias.upper(), _sql(p.this)) for p in sel.expressions
                        if isinstance(p, exp.Alias) and not (isinstance(p.this, exp.Column) and p.this.name.upper() == p.alias.upper()))
    return {"outputs": tuple(outputs), "tables": tables, "aliases": tuple(dict.fromkeys(aliases)), "joins": joins,
            "filters": filters, "group_by": group, "distinct": bool(sel.args.get("distinct")),
            "branches": len(leaves), "column_aliases": col_aliases}


def _analyse_merge(stmt: exp.Merge, resolver: _Resolver, cat: Catalog) -> dict:
    target = stmt.this
    t_alias = (target.alias or target.name).upper()
    using = stmt.args.get("using")
    sources, tables, aliases, joins, filters, notes = {}, [], [], [], [], []
    if isinstance(using, exp.Subquery):
        inner = using.this
        sc = build_scope(inner)
        u_alias = (using.alias or "SRC").upper()
        sources[u_alias] = sc if sc is not None else _MScope({}, inner)
        if sc is not None:
            for leaf in _leaf_scopes(sc):
                for k, v in leaf.sources.items():
                    if isinstance(v, exp.Table):
                        n = cat.normalise(_tname(v))
                        tables.append(TableUse(n, str(k).upper(), "source", _tname(v)))
                        aliases.append((str(k).upper(), n))
                joins += _joins_of(leaf.expression, cat)
                filters += _filters_of(leaf.expression)
    elif isinstance(using, exp.Table):
        u_alias = (using.alias or using.name).upper()
        sources[u_alias] = using
        n = cat.normalise(_tname(using))
        tables.append(TableUse(n, u_alias, "source", _tname(using)))
        aliases.append((u_alias, n))
    else:
        u_alias = "SRC"
        notes.append("MERGE source is not a table or subquery; its lineage could not be traced")
    sources[t_alias] = target
    scope = _MScope(sources)
    on = stmt.args.get("on")
    keys = []
    if on is not None:
        filters.insert(0, FilterUse("MERGE ON", _sql(on)))
        for eq in on.find_all(exp.EQ):
            for side in (eq.left, eq.right):
                if isinstance(side, exp.Column) and side.table.upper() == t_alias and side.name.upper() not in keys:
                    keys.append(side.name.upper())
    outputs, pos = [], 1
    whens = stmt.args.get("whens")
    for w in (whens.expressions if whens is not None else []):
        then = w.args.get("then")
        cond = w.args.get("condition")
        label = "WHEN MATCHED" if w.args.get("matched") else "WHEN NOT MATCHED"
        if cond is not None:
            filters.append(FilterUse(label + " AND", _sql(cond)))
        if isinstance(then, exp.Update):
            for e in then.expressions:
                if isinstance(e, exp.EQ) and isinstance(e.left, exp.Column):
                    outputs.append(_build_output(pos, e.left.name, e, e.right, None, resolver, scope, "merge_update"))
                    pos += 1
        elif isinstance(then, exp.Insert):
            cols = then.this.expressions if isinstance(then.this, exp.Tuple) else []
            vals = then.expression.expressions if isinstance(then.expression, exp.Tuple) else []
            if not cols:
                notes.append("MERGE ... INSERT has no column list; values are matched to target columns by position")
            for i, v in enumerate(vals):
                nm = cols[i].name if i < len(cols) else f"POSITION_{i + 1}"
                outputs.append(_build_output(pos, nm, v, v, None, resolver, scope, "merge_insert"))
                pos += 1
        else:
            notes.append(f"{label}: {type(then).__name__ if then is not None else 'DELETE'} branch does not map columns")
    return {"outputs": tuple(outputs), "tables": tables, "aliases": tuple(dict.fromkeys(aliases)), "joins": joins,
            "filters": filters, "group_by": (), "distinct": False, "branches": 1, "column_aliases": (),
            "merge_keys": tuple(keys), "notes": tuple(notes)}


def _target_of(node) -> tuple:
    """(written target name, explicit column list)"""
    if isinstance(node, exp.Schema):
        return _tname(node.this), tuple(c.name.upper() for c in node.expressions)
    if isinstance(node, exp.Table):
        return _tname(node), ()
    return "", ()


def _ctes_of(stmt) -> list:
    w = stmt.find(exp.With)
    return [c.alias.upper() for c in w.expressions] if w is not None else []


def analyze_statement(sql: str, structures=(), statement: "exp.Expression | None" = None) -> EtlModel:
    """Analyse ONE statement. ``statements`` from parse_statements may be passed in; otherwise ``sql`` must hold one."""
    cat, res = Catalog(structures), None
    m = EtlModel(sql=sql)
    try:
        stmt = statement if statement is not None else (parse_statements(sql) or [None])[0]
    except SqlglotError as exc:
        m.error = str(exc).splitlines()[0][:300]
        return m
    if stmt is None:
        m.error = "No SQL statement found."
        return m
    resolver = _Resolver(cat)
    ctes = _ctes_of(stmt)
    try:
        if isinstance(stmt, exp.Insert):
            body = stmt.expression
            m.kind = STMT_INSERT
            m.target, m.target_columns = _target_of(stmt.this)
            if not isinstance(body, (exp.Select, exp.Union, exp.Subquery)):
                m.parse_ok, m.error = True, ("INSERT ... VALUES / other forms carry literal values, not a SELECT; "
                                              "no column lineage can be derived")
                m.kind = STMT_OTHER
                return m
            m.positional = not m.target_columns
            data = _analyse_select(body.this if isinstance(body, exp.Subquery) else body, resolver, cat, ctes)
        elif isinstance(stmt, exp.Merge):
            m.kind = STMT_MERGE
            m.target, _ = _target_of(stmt.this)
            data = _analyse_merge(stmt, resolver, cat)
        elif isinstance(stmt, exp.Create) and isinstance(stmt.expression, (exp.Select, exp.Union, exp.Subquery)):
            kind = (stmt.args.get("kind") or "").upper()
            m.kind = STMT_VIEW if kind == "VIEW" else STMT_CTAS
            m.target, m.target_columns = _target_of(stmt.this)
            body = stmt.expression
            data = _analyse_select(body.this if isinstance(body, exp.Subquery) else body, resolver, cat, ctes)
        elif isinstance(stmt, (exp.Select, exp.Union, exp.Subquery)):
            m.kind = STMT_SELECT
            data = _analyse_select(stmt.this if isinstance(stmt, exp.Subquery) else stmt, resolver, cat, ctes)
        else:
            m.parse_ok, m.kind = True, STMT_OTHER
            m.error = f"{type(stmt).__name__.upper()} statements do not load data in a way this module can map."
            return m
    except SqlglotError as exc:
        m.error = f"Could not analyse the statement: {str(exc).splitlines()[0][:200]}"
        return m
    m.parse_ok = True
    m.outputs, m.joins, m.filters = data["outputs"], tuple(data["joins"]), tuple(data["filters"])
    m.tables = tuple(data["tables"]) + tuple(TableUse(c, c, "cte") for c in ctes)
    if m.target:
        m.tables += (TableUse(cat.normalise(m.target), "", "target", m.target),)
    m.ctes, m.table_aliases = tuple(ctes), data["aliases"]
    m.column_aliases, m.group_by = data["column_aliases"], data["group_by"]
    m.distinct, m.union_branches = data["distinct"], data["branches"]
    m.merge_keys, m.notes = data.get("merge_keys", ()), data.get("notes", ())
    if m.target_columns:      # names of unnamed expressions are irrelevant when the INSERT / view lists its columns
        m.outputs = tuple(OutputColumn(**{**o.__dict__, "reasons": tuple(
            r for r in o.reasons if not r.startswith("unnamed expression"))}) for o in m.outputs)
    return m


_STMT_LABEL = {"TruncateTable": "TRUNCATE", "Delete": "DELETE", "Drop": "DROP", "Alter": "ALTER", "Update": "UPDATE",
               "Use": "USE", "Set": "SET", "Command": "COMMAND", "Create": "CREATE", "Insert": "INSERT"}


def analyze_script(sql: str, structures=()) -> EtlScript:
    """Analyse a script: data-loading statements are modelled, the rest (TRUNCATE, DELETE, ...) are listed."""
    if not isinstance(sql, str) or not sql.strip():
        return EtlScript(error="No SQL was supplied.")
    try:
        stmts = parse_statements(sql)
    except SqlglotError as exc:
        return EtlScript(error=f"The SQL could not be parsed: {str(exc).splitlines()[0][:300]}")
    if not stmts:
        return EtlScript(error="No SQL statement found.")
    models, other = [], []
    for st in stmts:
        m = analyze_statement(st.sql(dialect="snowflake"), structures, st)
        if m.is_load:
            models.append(m)
        else:
            other.append((_STMT_LABEL.get(type(st).__name__, type(st).__name__.upper()),
                          " ".join(st.sql(dialect="snowflake", comments=False).split())[:300]))
    if not models:
        return EtlScript((), tuple(other), "No data-loading statement (INSERT ... SELECT, MERGE, CREATE ... AS SELECT or SELECT) was found.")
    return EtlScript(tuple(models), tuple(other), "")
