"""A fake Snowflake connector for tests: answers metadata, EXPLAIN, probe and SELECT statements from fixtures.
No network, no credentials. Records every statement it receives (``log``) so tests can assert what was sent."""
import re


class FakeCursor:
    def __init__(self, conn):
        self.conn, self.description, self._rows = conn, None, []

    def execute(self, sql, params=None, timeout=None):
        c = self.conn
        c.log.append((sql, params))
        up = sql.upper()
        self.description, self._rows = None, []
        if up.startswith("USE SECONDARY ROLES"):
            return
        if c.fail_on:
            for needle, exc in c.fail_on.items():
                if needle.upper() in up:
                    raise exc
        if "INFORMATION_SCHEMA.TABLES" in up and params:
            s = c.find(*params)
            self.description = (("TABLE_TYPE",), ("ROW_COUNT",))
            self._rows = [(s.table_type, s.row_count)] if s else []
        elif "INFORMATION_SCHEMA.COLUMNS" in up and params:
            s = c.find(*params)
            self.description = tuple((n,) for n in ("S", "T", "C", "P", "D", "N", "L", "PR", "SC", "DF", "CM", "ID"))
            self._rows = [(x.schema, x.table, x.name, x.position, x.data_type, "YES" if x.nullable else "NO",
                           x.char_max_length, x.numeric_precision, x.numeric_scale, x.default, x.comment,
                           "YES" if x.is_identity else "NO")
                          for x in (s.columns if s else ())]
        elif up.startswith("SHOW PRIMARY KEYS"):
            names = re.findall(r'"([^"]+)"', sql)
            s = c.find(names[1], names[2]) if len(names) >= 3 else None
            self.description = tuple((n,) for n in ("created_on", "database_name", "schema_name", "table_name",
                                                    "column_name", "key_sequence"))
            self._rows = [("t", s.database, s.schema, s.name, col, i) for i, col in enumerate(s.primary_key, 1)] if s else []
        elif up.startswith("EXPLAIN USING TABULAR"):
            rows = next((rs for needle, rs in c.plans.items() if needle.upper() in up), c.plan_rows)
            self.description = tuple((n,) for n in PLAN_COLUMNS)
            self._rows = [tuple(r.get(n) for n in PLAN_COLUMNS) for r in rows]
        elif up.startswith("EXPLAIN USING TEXT"):
            self.description = (("content",),)
            self._rows = [("GlobalStats:",), ("  partitionsTotal=1",)]
        elif "TABLE(INFORMATION_SCHEMA.QUERY_HISTORY" in up:
            ids = [p for p in (params or ()) if not str(p).endswith("%")]
            hist = c.history_rows(ids if ids else None)
            self.description = tuple((n,) for n in HISTORY_COLUMNS)
            self._rows = [tuple(h.get(n) for n in HISTORY_COLUMNS) for h in hist]
        elif up.startswith("WITH G AS"):
            self.description = (("a",), ("b",), ("c",), ("d",))
            self._rows = [c.probe["agg"]]
        elif "HAVING COUNT(*) > 1" in up:
            self.description = (("k",), ("c",))
            self._rows = list(c.probe["samples"])
        elif "IS NULL" in up and up.startswith("SELECT COUNT(*)"):
            self.description = (("n",),)
            self._rows = [(c.probe["nulls"],)]
        elif up.startswith(("SELECT", "WITH")):
            cols, rows = next(((cs, rs) for needle, (cs, rs) in c.results.items() if needle.upper() in up),
                              (c.result_columns, c.result_rows))
            self.description = tuple((n,) for n in cols)
            self._rows = list(rows)
            self.sfqid = c.next_qid(sql)            # like the real connector: set after a statement runs

    def fetchmany(self, n):
        return self._rows[:n]

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def close(self):
        pass


PLAN_COLUMNS = ("step", "id", "parentOperators", "operation", "objects", "alias", "expressions", "partitionsTotal",
                "partitionsAssigned", "bytesAssigned")
HISTORY_COLUMNS = ("QUERY_ID", "EXECUTION_STATUS", "ERROR_MESSAGE", "TOTAL_ELAPSED_TIME", "COMPILATION_TIME",
                   "EXECUTION_TIME", "QUEUED_PROVISIONING_TIME", "QUEUED_REPAIR_TIME", "QUEUED_OVERLOAD_TIME",
                   "BYTES_SCANNED", "ROWS_PRODUCED", "WAREHOUSE_NAME", "WAREHOUSE_SIZE", "QUERY_TAG", "START_TIME")
DEFAULT_PLAN = [
    {"operation": "GlobalStats", "partitionsTotal": 2, "partitionsAssigned": 2, "bytesAssigned": 463872},
    {"step": 1, "id": 0, "operation": "Result", "expressions": "C.REGION, COUNT(*)"},
    {"step": 1, "id": 1, "parentOperators": "[0]", "operation": "InnerJoin", "expressions": "joinKey: (C.CUSTOMER_ID = A.CUSTOMER_ID)"},
    {"step": 1, "id": 2, "parentOperators": "[1]", "operation": "TableScan", "objects": "DB.RAW.CUSTOMER", "alias": "C",
     "expressions": "CUSTOMER_ID, REGION", "partitionsTotal": 1, "partitionsAssigned": 1, "bytesAssigned": 75264},
    {"step": 1, "id": 3, "parentOperators": "[1]", "operation": "TableScan", "objects": "DB.RAW.CUSTOMER_ALERT", "alias": "A",
     "expressions": "CUSTOMER_ID, SEVERITY", "partitionsTotal": 1, "partitionsAssigned": 1, "bytesAssigned": 388608},
]


class FakeConn:
    def __init__(self, structures=(), fail_on=None, result_columns=("X",), result_rows=((1,),),
                 probe=None, results=None, plan_rows=None, plans=None, history=None):
        self.plan_rows = plan_rows if plan_rows is not None else DEFAULT_PLAN
        self.plans = plans or {}              # {sql substring: plan rows}
        self.history = history                # dict {query_id: fields} or callable(query_id) -> fields; None = empty
        self.qids, self._n = {}, 0
        self.structures = list(structures)
        self.fail_on = fail_on or {}
        self.result_columns, self.result_rows = result_columns, result_rows
        self.results = results or {}          # {sql substring: (columns, rows)}; first match wins
        self.probe = probe or {"agg": (100, 98, 2, 2), "samples": [(7, 2), (9, 2)], "nulls": 0}
        self.log, self.closed = [], False

    def find(self, schema, table):
        return next((s for s in self.structures
                     if s.schema.upper() == str(schema).upper() and s.name.upper() == str(table).upper()), None)

    def next_qid(self, sql):
        self._n += 1
        qid = f"00000000-0000-0000-0000-{self._n:012d}"
        self.qids[qid] = sql
        return qid

    def history_rows(self, ids):
        """Rows the fake QUERY_HISTORY would return: only ids it knows (as the real view omits unknown/other-user ids)."""
        if self.history is None:
            return []
        wanted = list(self.qids) if ids is None else [i for i in ids if i in self.qids]
        out = []
        for qid in wanted:
            fields = self.history(qid) if callable(self.history) else self.history.get(qid)
            if fields is not None:
                out.append({"QUERY_ID": qid, "EXECUTION_STATUS": "SUCCESS", **fields})
        return out

    def cursor(self):
        return FakeCursor(self)

    def close(self):
        self.closed = True

    @property
    def statements(self):
        """Statements sent, excluding the session-setup USE SECONDARY ROLES NONE."""
        return [s for s, _ in self.log if not s.upper().startswith("USE SECONDARY ROLES")]
