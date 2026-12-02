"""Static analysis of Snowflake SQL against REAL table metadata (SQLGlot AST + supplied structures).

What this is: a set of structural checks (names, scopes, joins, NULL traps, types, filters, INSERT mapping).
What this is not: proof of correctness. Parsing and these checks cannot show that the SQL returns the rows
the business wants; they also cannot check objects whose metadata was not supplied. Findings are labelled
accordingly and DISCLAIMER is shown wherever results are displayed. Nothing here touches Snowflake.
"""
from __future__ import annotations

import difflib
from dataclasses import dataclass, field

from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.scope import traverse_scope

from copilot.services.sql_validator import CAT_DDL, CAT_DML, CAT_OTHER, CAT_SELECT, parse_statements, validate_sql
from copilot.services.structure_compare import INCOMPATIBLE, LOSSY, MATCH, COMPATIBLE, NEEDS_CAST, parse_type, type_compat

DISCLAIMER = ("Parsing and these checks look at syntax and structure only. They cannot prove that the SQL is "
              "semantically correct, i.e. that it returns the rows the business intends. Objects without supplied "
              "metadata are not checked. Review the logic and compare results with known values before relying on it.")

ERROR, WARNING, INFO = "error", "warning", "info"
_LEVEL_RANK = {ERROR: 0, WARNING: 1, INFO: 2}
_PSEUDO = {"NEXTVAL", "CURRVAL"}
_CMP = (exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE)
_NUMERIC_FAMILIES = {"NUMBER", "FLOAT"}
_TEMPORAL_FAMILIES = {"DATE", "TIME", "TS_NTZ", "TS_LTZ", "TS_TZ"}

KIND_BY_TYPE = (
    (exp.Insert, "INSERT"), (exp.Update, "UPDATE"), (exp.Delete, "DELETE"), (exp.Merge, "MERGE"),
    (exp.Create, "CREATE"), (exp.Drop, "DROP"), (exp.Alter, "ALTER"), (exp.TruncateTable, "TRUNCATE"),
)


@dataclass(frozen=True)
class Finding:
    level: str
    check: str
    message: str
    statement: int = 1
    hint: str = ""


@dataclass(frozen=True)
class JoinCandidate:
    """A join whose key uniqueness can be checked against the real data (read-only probe)."""
    statement: int
    table: str                  # qualified name of the table whose key should be unique
    columns: tuple
    declared_pk: bool           # key covers a declared (informational, unenforced) primary key
    note: str = ""


@dataclass(frozen=True)
class StatementAnalysis:
    index: int
    sql: str
    kind: str                   # SELECT, INSERT, UPDATE, DELETE, MERGE, CREATE, DROP, ALTER, TRUNCATE, OTHER
    category: str               # SELECT | DML | DDL | OTHER (from the safety validator)
    syntax_valid: bool
    executable: bool            # exactly one read-only SELECT (the only thing this app may run)
    findings: tuple = ()
    tables: tuple = ()
    candidates: tuple = ()


@dataclass(frozen=True)
class AnalysisReport:
    statements: tuple
    statement_count: int
    disclaimer: str = DISCLAIMER

    @property
    def findings(self) -> list:
        return [f for s in self.statements for f in s.findings]

    @property
    def errors(self) -> list:
        return [f for f in self.findings if f.level == ERROR]

    @property
    def warnings(self) -> list:
        return [f for f in self.findings if f.level == WARNING]

    @property
    def candidates(self) -> list:
        return [c for s in self.statements for c in s.candidates]

    @property
    def syntax_valid(self) -> bool:
        return bool(self.statements) and all(s.syntax_valid for s in self.statements)


def _label(node) -> str:
    return node.sql(dialect="snowflake") if node is not None else "?"


class SqlAnalyzer:
    def __init__(self, structures=(), large_table_rows: int = 10_000, huge_table_rows: int = 100_000):
        self._known = [s for s in structures if s is not None]
        self._large, self._huge = large_table_rows, huge_table_rows

    # ------------------------------------------------------------------ API
    def analyze(self, sql_text: str) -> AnalysisReport:
        if not isinstance(sql_text, str) or not sql_text.strip():
            return AnalysisReport((StatementAnalysis(1, "", "OTHER", "OTHER", False, False, (
                Finding(ERROR, "syntax", "No SQL provided."),)),), 0)
        try:
            parsed = parse_statements(sql_text)
        except SqlglotError as exc:
            first = (str(exc).strip().splitlines() or ["unknown parse error"])[0]
            return AnalysisReport((StatementAnalysis(1, sql_text.strip(), "UNPARSEABLE", "OTHER", False, False, (
                Finding(ERROR, "syntax", f"Syntax error: {first}",
                        hint="Snowflake SQL syntax (SQLGlot parser). Fix the syntax, then re-run the checks."),)),), 0)
        if not parsed:
            return AnalysisReport((StatementAnalysis(1, sql_text.strip(), "OTHER", "OTHER", False, False, (
                Finding(ERROR, "syntax", "No SQL statement found (comments only?)."),)),), 0)

        count = len(parsed)
        results = []
        for i, stmt in enumerate(parsed, 1):
            text = sql_text.strip() if count == 1 else stmt.sql(dialect="snowflake", pretty=True)
            results.append(self._analyze_statement(i, stmt, text, count))
        return AnalysisReport(tuple(results), count)

    # ------------------------------------------------------------ per statement
    def _analyze_statement(self, idx: int, stmt, text: str, count: int) -> StatementAnalysis:
        v = validate_sql(stmt.sql(dialect="snowflake"))
        kind = next((k for t, k in KIND_BY_TYPE if isinstance(stmt, t)), None)
        if kind is None:
            kind = "SELECT" if v.category == CAT_SELECT else "OTHER"
        findings, candidates, tables = [], [], []
        add = lambda level, check, msg, hint="": findings.append(Finding(level, check, msg, idx, hint))

        if count > 1 and idx == 1:
            add(WARNING, "statement_count",
                f"The input contains {count} statements. This application only ever executes a single SELECT; "
                f"statements are analysed separately and the rest are download-only.")
        if v.category == CAT_DML:
            add(INFO, "classification", f"{kind} is DML: it can change data. It will NOT be executed by this "
                "application. Download the script and run it manually in Snowflake after review.")
        elif v.category == CAT_DDL:
            add(INFO, "classification", f"{kind} is DDL: it can change structures. It will NOT be executed by this "
                "application. Download the script and run it manually in Snowflake after review.")
        elif v.category == CAT_OTHER:
            add(INFO, "classification", f"{kind} is not a SELECT; it will NOT be executed by this application.")
        else:
            add(INFO, "classification", "Read-only SELECT.")
        if kind in ("UPDATE", "DELETE") and stmt.args.get("where") is None:
            add(ERROR, "missing_filter", f"{kind} without a WHERE clause affects every row of the table.")

        steps = (self._check_tables, self._check_identifiers, self._check_scopes, self._check_null_traps,
                 self._check_insert_target)
        ctx = {"stmt": stmt, "idx": idx, "add": add, "tables": tables, "candidates": candidates, "scopes": {}}
        for step in steps:
            try:
                step(ctx)
            except Exception as exc:       # an analysis bug must never break the UI
                add(INFO, "analysis_skipped", f"{step.__name__.lstrip('_')} could not run ({type(exc).__name__}).")
        findings.sort(key=lambda f: _LEVEL_RANK[f.level])
        return StatementAnalysis(idx, text, kind, v.category, v.is_valid_syntax, v.is_executable,
                                 tuple(findings), tuple(tables), tuple(candidates))

    # ---------------------------------------------------------------- tables
    def _resolve(self, table: exp.Table):
        name, sch, cat = table.name.upper(), (table.db or "").upper(), (table.catalog or "").upper()
        hits = [s for s in self._known if s.name.upper() == name
                and (not sch or s.schema.upper() == sch) and (not cat or s.database.upper() == cat)]
        return hits[0] if len(hits) == 1 else None

    def _check_tables(self, ctx):
        stmt, add = ctx["stmt"], ctx["add"]
        ctes = {c.alias_or_name.upper() for c in stmt.find_all(exp.CTE)}
        created = set()
        if isinstance(stmt, (exp.Create, exp.Alter, exp.Drop, exp.TruncateTable)):
            first = stmt.this.find(exp.Table) if stmt.this is not None else None
            if first is not None:
                created.add(id(first))              # the object being created/altered/dropped
        seen = set()
        for t in stmt.find_all(exp.Table):
            if not t.name or (not t.db and t.name.upper() in ctes):
                continue
            if id(t) in created:
                ctx["tables"].append(".".join(p for p in (t.catalog, t.db, t.name) if p))
                continue
            ref = ".".join(p for p in (t.catalog, t.db, t.name) if p)
            if ref.upper() in seen:
                continue
            seen.add(ref.upper())
            ctx["tables"].append(ref)
            if self._resolve(t) is None and self._known:
                same = [s for s in self._known if s.name.upper() == t.name.upper()]
                if len(same) > 1:
                    add(WARNING, "table_unknown", f"{ref} is ambiguous: {', '.join(s.qualified for s in same)}.",
                        "Qualify it as DATABASE.SCHEMA.TABLE.")
                else:
                    close = difflib.get_close_matches(t.name.upper(), [s.name.upper() for s in self._known], 1, 0.7)
                    add(WARNING, "table_unknown",
                        f"{ref} is not in the supplied metadata, so column checks involving it were skipped."
                        + (f" Did you mean {close[0]}?" if close else ""),
                        "Add it as the source or target table, or confirm it exists in Snowflake.")

    # ----------------------------------------------------------- identifiers
    def _check_identifiers(self, ctx):
        stmt, add = ctx["stmt"], ctx["add"]
        known_names = {c.name.upper() for s in self._known for c in s.columns} | {s.name.upper() for s in self._known}
        done = set()
        for ident in stmt.find_all(exp.Identifier):
            name = ident.name
            if name in done:
                continue
            done.add(name)
            if len(name) > 255:
                add(ERROR, "identifier", f"Identifier is longer than 255 characters ({len(name)}).")
            elif ident.args.get("quoted") and name != name.upper():
                exact = name.upper() in known_names
                add(WARNING, "identifier",
                    f'Quoted identifier "{name}" is case-sensitive. Objects created without quotes are stored in '
                    f"upper case, so this "
                    + ("will NOT match the existing upper-case object." if exact else "may not match any object."),
                    "Remove the quotes, or use the exact stored case.")
            elif ident.args.get("quoted") and not name.replace("_", "").replace("$", "").isalnum():
                add(INFO, "identifier", f'Identifier "{name}" contains special characters and must always be quoted.')

    # ----------------------------------------------------------------- scopes
    def _source_columns(self, source):
        """({UPPER name: ColumnInfo|None}, label) or (None, label) when the columns are unknown."""
        if isinstance(source, exp.Table):
            s = self._resolve(source)
            if s is None:
                return None, _label(source)
            return {c.name.upper(): c for c in s.columns}, s.qualified
        expression = getattr(source, "expression", None)
        if expression is not None:
            selects = getattr(expression, "expressions", None) or []
            if any(isinstance(e, exp.Star) or (isinstance(e, exp.Column) and isinstance(e.this, exp.Star))
                   for e in selects):
                return None, "derived table"
            try:
                return {n.upper(): None for n in expression.named_selects}, "derived table"
            except Exception:
                return None, "derived table"
        return None, "table function"

    def _check_scopes(self, ctx):
        stmt, add, idx = ctx["stmt"], ctx["add"], ctx["idx"]
        if not any(True for _ in stmt.find_all(exp.Select)):
            return
        scopes = traverse_scope(stmt)
        by_expr = {}
        for scope in scopes:
            if isinstance(scope.expression, exp.Select):
                by_expr[id(scope.expression)] = scope
        for scope in scopes:
            if not isinstance(scope.expression, exp.Select):
                continue
            src_map = {}
            for alias in scope.selected_sources:
                cols, label = self._source_columns(scope.sources.get(alias))
                src_map[alias.upper()] = (cols, label, scope.sources.get(alias))
            ctx["scopes"][id(scope.expression)] = src_map
            self._columns(scope, src_map, by_expr, ctx)
            self._joins(scope, src_map, ctx)
            self._type_checks(scope, src_map, ctx)
        self._missing_filters(stmt, ctx)

    def _lookup(self, col: exp.Column, scope, src_map, by_expr):
        """Resolve a column to (alias, label, ColumnInfo|None, found: True/False/None[unknown])."""
        name = col.name.upper()
        qual = col.table.upper() if col.table else ""
        s = scope
        while s is not None:                       # own scope first, then enclosing scopes (correlation)
            smap = src_map if s is scope else self._scope_sources(s)
            if qual:
                if qual in smap:
                    cols, label, _ = smap[qual]
                    if cols is None:
                        return qual, label, None, None
                    return (qual, label, cols[name], True) if name in cols else (qual, label, None, False)
            else:
                cands = [(a, lab, cols[name]) for a, (cols, lab, _) in smap.items() if cols and name in cols]
                unknown = any(cols is None for cols, _, _ in smap.values())
                if len(cands) > 1 and s is scope:
                    return None, ", ".join(f"{lab} ({a.lower()})" for a, lab, _ in cands), None, "ambiguous"
                if len(cands) == 1:
                    a, lab, info = cands[0]
                    return a, lab, info, True
                if unknown and s is scope:
                    return None, "", None, None
            s = s.parent
        return None, "", None, (None if (not qual and any(c is None for c, _, _ in src_map.values())) else False)

    def _scope_sources(self, scope):
        out = {}
        if isinstance(getattr(scope, "expression", None), exp.Select):
            for alias in scope.selected_sources:
                cols, label = self._source_columns(scope.sources.get(alias))
                out[alias.upper()] = (cols, label, scope.sources.get(alias))
        return out

    def _columns(self, scope, src_map, by_expr, ctx):
        add = ctx["add"]
        aliases = {e.alias.upper() for e in scope.expression.expressions if e.alias}
        reported = set()
        for col in scope.columns:
            if isinstance(col.this, exp.Star) or col.find_ancestor(exp.Select) is not scope.expression:
                continue
            name = col.name.upper()
            if name in _PSEUDO or "$" in name or (not col.table and name in aliases):
                continue
            alias, label, info, found = self._lookup(col, scope, src_map, by_expr)
            shown = f"{col.table + '.' if col.table else ''}{col.name}"
            key = (shown.upper(), found)
            if key in reported:
                continue
            reported.add(key)
            if found == "ambiguous":
                add(ERROR, "ambiguous_column", f"Column {col.name} is ambiguous; it exists in {label}.",
                    "Qualify it with a table alias, e.g. t." + col.name)
            elif found is False:
                if col.table and col.table.upper() not in src_map and not self._outer_has(scope, col.table.upper()):
                    add(ERROR, "missing_column", f"{shown}: '{col.table}' is not a table or alias in this query.")
                else:
                    pool = []
                    if col.table and col.table.upper() in src_map and src_map[col.table.upper()][0]:
                        pool = list(src_map[col.table.upper()][0])
                    else:
                        for cols, _, _ in src_map.values():
                            pool += list(cols or [])
                    close = difflib.get_close_matches(name, pool, 2, 0.6)
                    where = f" in {label}" if label else ""
                    add(ERROR, "missing_column", f"Column {shown} was not found{where}."
                        + (f" Similar: {', '.join(close)}." if close else ""),
                        "Check the column name against the table structure.")

    def _outer_has(self, scope, qual):
        s = scope.parent
        while s is not None:
            if qual in self._scope_sources(s):
                return True
            s = s.parent
        return False

    # ----------------------------------------------------------------- joins
    def _joins(self, scope, src_map, ctx):
        add, idx = ctx["add"], ctx["idx"]
        sel = scope.expression
        where = sel.args.get("where")
        for join in sel.args.get("joins") or []:
            target = join.this
            alias = (target.alias_or_name if hasattr(target, "alias_or_name") else "").upper()
            side = (join.args.get("side") or "").upper()
            kind = (join.args.get("kind") or "").upper()
            on, using = join.args.get("on"), join.args.get("using")
            jtxt = f"{side + ' ' if side else ''}{kind + ' ' if kind else ''}JOIN {_label(target)}".strip()
            if kind == "CROSS":
                add(WARNING, "join_condition", f"{jtxt}: CROSS JOIN multiplies every row by every row. Intended?")
                continue
            if on is None and using is None:
                eq = self._where_links(where, alias, src_map) if where is not None else False
                if eq:
                    add(INFO, "join_condition", f"Implicit (comma) join with {_label(target)}; the join condition is "
                        "in WHERE. Prefer explicit JOIN ... ON.")
                else:
                    add(ERROR, "join_condition", f"Comma join with {_label(target)} and no linking condition in "
                        "WHERE: this is a cartesian product.", "Add a join condition.")
                continue
            pairs = []
            if on is not None:
                for eqn in on.find_all(exp.EQ):
                    l, r = eqn.left, eqn.right
                    if isinstance(l, exp.Column) and isinstance(r, exp.Column):
                        pairs.append((l, r))
                if not pairs:
                    add(WARNING, "join_condition", f"{jtxt}: the ON condition does not compare two columns, so it "
                        "may not relate the tables (cartesian or constant join).", _label(on))
            keyed = {}
            for l, r in pairs:
                li = self._lookup(l, scope, src_map, {})
                ri = self._lookup(r, scope, src_map, {})
                for (a, lab, info, f), other in ((li, ri), (ri, li)):
                    if f is True and a:
                        keyed.setdefault(a, []).append((info, other))
                if li[3] is True and ri[3] is True and li[2] is not None and ri[2] is not None:
                    level, why = type_compat(li[2].display_type, ri[2].display_type)
                    if parse_type(li[2].display_type).family != parse_type(ri[2].display_type).family:
                        add(WARNING, "type_compat", f"{jtxt}: join keys have different types "
                            f"({l.sql()} {li[2].display_type} = {r.sql()} {ri[2].display_type}); {why}. An implicit "
                            "cast can change which rows match and defeat partition pruning.")
                    elif level in (LOSSY, INCOMPATIBLE):
                        add(WARNING, "type_compat", f"{jtxt}: {l.sql()} = {r.sql()}: {why}.")
                for info in (li[2], ri[2]):
                    if info is not None and info.nullable:
                        add(INFO, "null_handling", f"{jtxt}: key {info.name} is nullable; rows with NULL keys never "
                            "match in a join.")
                        break
            self._fanout(jtxt, alias, keyed, src_map, ctx)
            if side == "LEFT" and where is not None and alias:
                misuse = self._where_on_right(where, alias)
                if misuse:
                    add(WARNING, "null_handling", f"{jtxt}: WHERE filters on {misuse} (right side of a LEFT JOIN); "
                        "rows without a match are removed, so it behaves like an INNER JOIN.",
                        "Move the condition into the ON clause if you want to keep unmatched rows.")

    def _where_links(self, where, alias, src_map) -> bool:
        for eqn in where.find_all(exp.EQ):
            if isinstance(eqn.left, exp.Column) and isinstance(eqn.right, exp.Column):
                t = {eqn.left.table.upper(), eqn.right.table.upper()}
                if alias in t and len(t) == 2:
                    return True
        return False

    def _where_on_right(self, where, alias) -> str:
        for node in where.find_all(*_CMP, exp.In, exp.Like, exp.Between):
            if isinstance(node.parent, exp.Is):
                continue
            for col in node.find_all(exp.Column):
                if col.table and col.table.upper() == alias:
                    return col.sql()
        return ""

    def _fanout(self, jtxt, alias, keyed, src_map, ctx):
        """Potential duplicate-join (row multiplication) detection from key columns + declared keys."""
        add, idx = ctx["add"], ctx["idx"]
        for a, entries in keyed.items():
            cols, label, node = src_map.get(a, (None, "", None))
            if not isinstance(node, exp.Table):
                continue
            struct = self._resolve(node)
            if struct is None:
                continue
            key_cols = tuple(sorted({e[0].name.upper() for e in entries if e[0] is not None}))
            if not key_cols:
                continue
            pk = {c.upper() for c in struct.primary_key}
            declared = bool(pk) and pk <= set(key_cols)
            if a != alias.upper():
                continue            # keys on the other side do not multiply this join's rows
            ctx["candidates"].append(JoinCandidate(idx, struct.qualified, key_cols, declared))
            if declared:
                add(INFO, "duplicate_join", f"{jtxt}: {struct.qualified}({', '.join(key_cols)}) is a declared primary "
                    "key, but Snowflake does not enforce keys. Duplicate key values would multiply rows.",
                    "Use the key-uniqueness check to test the real data.")
            else:
                add(WARNING, "duplicate_join", f"{jtxt}: {struct.qualified}({', '.join(key_cols)}) is not a declared "
                    "primary key. Each row on the left is repeated once per matching row here, so repeated key "
                    "values multiply rows (fan-out).",
                    "Use the key-uniqueness check to test the real data, or aggregate/deduplicate first.")

    # ------------------------------------------------------- types and literals
    def _type_checks(self, scope, src_map, ctx):
        add = ctx["add"]
        sel = scope.expression
        for node in sel.find_all(*_CMP):
            if node.find_ancestor(exp.Select) is not sel:
                continue
            col, lit = ((node.left, node.right) if isinstance(node.left, exp.Column) and isinstance(node.right, exp.Literal)
                        else (node.right, node.left) if isinstance(node.right, exp.Column) and isinstance(node.left, exp.Literal)
                        else (None, None))
            if col is None:
                continue
            _, _, info, found = self._lookup(col, scope, src_map, {})
            if found is not True or info is None:
                continue
            fam = parse_type(info.display_type).family
            if lit.is_string and fam in _NUMERIC_FAMILIES:
                add(WARNING, "type_compat", f"{col.sql()} ({info.display_type}) is compared with the string "
                    f"'{lit.name}'; the types differ and Snowflake must convert one side.")
            elif not lit.is_string and fam == "TEXT":
                add(WARNING, "type_compat", f"{col.sql()} ({info.display_type}) is compared with the number "
                    f"{lit.name}; the text column is converted per row, which can fail and defeat pruning.")
        for node in sel.find_all(exp.DPipe):
            if node.find_ancestor(exp.Select) is not sel:
                continue
            for col in node.find_all(exp.Column):
                _, _, info, found = self._lookup(col, scope, src_map, {})
                if found is True and info is not None and info.nullable:
                    add(INFO, "null_handling", f"Concatenation uses nullable column {col.sql()}; a NULL makes the "
                        "whole result NULL (consider COALESCE).")
                    break

    # ---------------------------------------------------------------- NULL traps
    def _check_null_traps(self, ctx):
        stmt, add = ctx["stmt"], ctx["add"]
        for node in stmt.find_all(exp.EQ, exp.NEQ):
            if isinstance(node.parent, exp.Update):        # SET col = NULL is an assignment, not a comparison
                continue
            if isinstance(node.left, exp.Null) or isinstance(node.right, exp.Null):
                add(ERROR, "null_handling", f"`{node.sql(dialect='snowflake')}` is never true: comparing with NULL "
                    "yields NULL.", "Use IS NULL / IS NOT NULL.")
        reported = False
        for node in stmt.find_all(exp.Not, exp.NEQ):
            is_not_in = isinstance(node, exp.Not) and isinstance(node.this, exp.In) and node.this.args.get("query")
            is_neq_all = isinstance(node, exp.NEQ) and isinstance(node.right, exp.All)
            if (is_not_in or is_neq_all) and not reported:
                reported = True
                add(WARNING, "null_handling", "NOT IN (subquery) returns no rows at all if the subquery produces "
                    "any NULL.", "Use NOT EXISTS, or filter NULLs inside the subquery.")

    # ------------------------------------------------------------ missing filters
    def _missing_filters(self, stmt, ctx):
        add = ctx["add"]
        if not isinstance(stmt, exp.Select):
            return
        sel = stmt
        if sel.args.get("where") or sel.args.get("limit") or sel.args.get("qualify"):
            return
        frm = sel.args.get("from_") or sel.args.get("from")
        for node in [frm.this] if frm is not None else []:
            for t in [node] if isinstance(node, exp.Table) else []:
                s = self._resolve(t)
                if s is not None and s.row_count and s.row_count >= self._large:
                    level = WARNING if s.row_count >= self._huge else INFO
                    add(level, "missing_filter", f"No WHERE or LIMIT: {s.qualified} has about {s.row_count:,} rows "
                        "(Snowflake metadata) and will be scanned in full.")
        if any(isinstance(e, exp.Star) for e in sel.expressions):
            add(INFO, "select_star", "SELECT * returns every column; list columns explicitly for stable results.")

    # ---------------------------------------------------------- INSERT mapping
    def _check_insert_target(self, ctx):
        stmt, add = ctx["stmt"], ctx["add"]
        if not isinstance(stmt, exp.Insert):
            return
        query = stmt.expression
        target_node = stmt.this.this if isinstance(stmt.this, exp.Schema) else stmt.this
        if not isinstance(target_node, exp.Table):
            return
        struct = self._resolve(target_node)
        if struct is None:
            return           # already reported as an unknown table
        listed = [i.name for i in stmt.this.expressions] if isinstance(stmt.this, exp.Schema) else None
        if not isinstance(query, (exp.Select, exp.Union)):
            return
        first = query if isinstance(query, exp.Select) else query.find(exp.Select)
        items = list(first.expressions)
        if any(isinstance(e, exp.Star) for e in items):
            add(WARNING, "insert_mapping", "INSERT ... SELECT * maps columns by position; list them explicitly.")
            return
        if listed is None:
            add(WARNING, "insert_mapping", f"INSERT INTO {struct.qualified} has no column list, so values are "
                "assigned by position.", "List the target columns explicitly.")
            target_cols = [c.name for c in struct.columns]
        else:
            target_cols = listed
        missing = [c for c in target_cols if not struct.has_column(c)]
        for c in missing:
            close = difflib.get_close_matches(c.upper(), [x.name.upper() for x in struct.columns], 1, 0.6)
            add(ERROR, "missing_column", f"Target column {c} does not exist in {struct.qualified}."
                + (f" Similar: {close[0]}." if close else ""))
        if len(items) != len(target_cols):
            add(ERROR, "insert_mapping", f"The SELECT returns {len(items)} column(s) but {len(target_cols)} target "
                f"column(s) are being filled.")
        provided = {c.upper() for c in target_cols}
        for c in struct.columns:
            if not c.nullable and not c.default and not c.is_identity and c.name.upper() not in provided:
                add(WARNING, "insert_mapping", f"Target column {c.name} is NOT NULL without a default and is not "
                    "filled; the insert fails unless it is an identity column.")
        smap = ctx["scopes"].get(id(first), {})
        scope_like = None
        for scope in traverse_scope(stmt):
            if scope.expression is first:
                scope_like = scope
        for pos, (item, tname) in enumerate(zip(items, target_cols)):
            tcol = struct.column(tname)
            node = item.this if isinstance(item, exp.Alias) else item
            if tcol is None or not isinstance(node, exp.Column) or scope_like is None:
                continue
            _, _, info, found = self._lookup(node, scope_like, smap, {})
            if found is not True or info is None:
                continue
            level, why = type_compat(info.display_type, tcol.display_type)
            if level == INCOMPATIBLE:
                add(ERROR, "type_compat", f"{node.sql()} ({info.display_type}) -> {tcol.name} ({tcol.display_type}): {why}.")
            elif level in (LOSSY, NEEDS_CAST):
                add(WARNING, "type_compat", f"{node.sql()} ({info.display_type}) -> {tcol.name} "
                    f"({tcol.display_type}): {why}.")
            if info.nullable and not tcol.nullable:
                add(WARNING, "null_handling", f"{node.sql()} is nullable but target {tcol.name} is NOT NULL; NULL "
                    "values would make the insert fail.", "Filter or COALESCE the value.")
