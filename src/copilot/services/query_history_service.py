"""Real execution metadata for queries this session ran, from INFORMATION_SCHEMA.QUERY_HISTORY.

* Uses ONLY the INFORMATION_SCHEMA table function (your own recent queries). It never touches SNOWFLAKE.ACCOUNT_USAGE,
  which most roles cannot read and which lags by minutes to hours.
* Every number is what Snowflake reported. A column the view does not provide is reported as None ("not available"),
  never as 0. This view has no partitions-scanned or spill columns, so the module cannot show them; partition figures
  exist only as EXPLAIN plan estimates (see ExplainPlan), which are not measured execution.
"""
from __future__ import annotations

import statistics
from dataclasses import dataclass, field

from copilot.services.snowflake_service import QUERY_TAG, SnowflakeService, SnowflakeServiceError

WINDOW_HOURS = 6
RESULT_LIMIT = 10_000
COLUMNS = ("QUERY_ID", "EXECUTION_STATUS", "ERROR_MESSAGE", "TOTAL_ELAPSED_TIME", "COMPILATION_TIME", "EXECUTION_TIME",
           "QUEUED_PROVISIONING_TIME", "QUEUED_REPAIR_TIME", "QUEUED_OVERLOAD_TIME", "BYTES_SCANNED", "ROWS_PRODUCED",
           "WAREHOUSE_NAME", "WAREHOUSE_SIZE", "QUERY_TAG", "START_TIME")
_BASE = (f"SELECT {', '.join(COLUMNS)} FROM TABLE(INFORMATION_SCHEMA.QUERY_HISTORY("
         f"END_TIME_RANGE_START=>DATEADD('hour', -{WINDOW_HOURS}, CURRENT_TIMESTAMP()), RESULT_LIMIT=>{RESULT_LIMIT}))")


def _num(v):
    try:
        return None if v is None else int(v)
    except (TypeError, ValueError):
        return None


@dataclass(frozen=True)
class QueryProfile:
    query_id: str
    status: str = ""
    error_message: str = ""
    total_elapsed_ms: int | None = None
    compilation_ms: int | None = None
    execution_ms: int | None = None
    queued_ms: int | None = None            # sum of the queued_* columns that were reported
    bytes_scanned: int | None = None
    rows_produced: int | None = None
    warehouse_name: str = ""
    warehouse_size: str = ""                # empty when Snowflake did not report one
    query_tag: str = ""
    start_time: str = ""

    @property
    def possibly_cached(self) -> bool:
        """A result-cache hit looks like: succeeded, nothing scanned, near-zero execution time."""
        return self.status == "SUCCESS" and self.bytes_scanned == 0 and (self.execution_ms or 0) <= 5


@dataclass(frozen=True)
class HistoryResult:
    ok: bool
    profiles: dict = field(default_factory=dict)     # query_id -> QueryProfile
    missing: tuple = ()                              # ids Snowflake did not return (lag, other user, outside window)
    error_category: str = "none"
    message: str = ""


def _profile(row: dict) -> QueryProfile:
    q = [_num(row.get(k)) for k in ("QUEUED_PROVISIONING_TIME", "QUEUED_REPAIR_TIME", "QUEUED_OVERLOAD_TIME")]
    return QueryProfile(
        str(row.get("QUERY_ID")), str(row.get("EXECUTION_STATUS") or ""), str(row.get("ERROR_MESSAGE") or ""),
        _num(row.get("TOTAL_ELAPSED_TIME")), _num(row.get("COMPILATION_TIME")), _num(row.get("EXECUTION_TIME")),
        None if all(x is None for x in q) else sum(x or 0 for x in q), _num(row.get("BYTES_SCANNED")),
        _num(row.get("ROWS_PRODUCED")), str(row.get("WAREHOUSE_NAME") or ""), str(row.get("WAREHOUSE_SIZE") or ""),
        str(row.get("QUERY_TAG") or ""), str(row.get("START_TIME") or ""))


class QueryHistoryService:
    def __init__(self, snowflake: SnowflakeService):
        self._sf = snowflake

    def profiles(self, query_ids) -> HistoryResult:
        ids = [q for q in dict.fromkeys(query_ids) if q]
        if not ids:
            return HistoryResult(True)
        sql = _BASE + " WHERE QUERY_ID IN (" + ", ".join(["%s"] * len(ids)) + ")"
        try:
            res = self._sf.run_metadata_query(sql, tuple(ids))
        except SnowflakeServiceError as exc:
            return HistoryResult(False, error_category=exc.error_category, message=exc.message)
        profiles = {}
        for r in res.rows:
            row = {c.upper(): v for c, v in zip(res.columns, r)}
            p = _profile(row)
            profiles[p.query_id] = p
        return HistoryResult(True, profiles, tuple(i for i in ids if i not in profiles))

    def recent(self, limit: int = 20, tag_prefix: str = QUERY_TAG) -> HistoryResult:
        """The most recent queries run through this application (identified by its QUERY_TAG)."""
        sql = _BASE + " WHERE QUERY_TAG LIKE %s AND QUERY_TYPE = 'SELECT' ORDER BY START_TIME DESC LIMIT " + str(int(limit))
        try:
            res = self._sf.run_metadata_query(sql, (tag_prefix + "%",))
        except SnowflakeServiceError as exc:
            return HistoryResult(False, error_category=exc.error_category, message=exc.message)
        profiles = {}
        for r in res.rows:
            p = _profile({c.upper(): v for c, v in zip(res.columns, r)})
            profiles[p.query_id] = p
        return HistoryResult(True, profiles)


# ---------------------------------------------------------------- summaries
@dataclass(frozen=True)
class MetricSummary:
    n: int
    median: float | None
    minimum: float | None
    maximum: float | None


def summarize(values) -> MetricSummary:
    vals = [v for v in values if v is not None]
    if not vals:
        return MetricSummary(0, None, None, None)
    return MetricSummary(len(vals), float(statistics.median(vals)), float(min(vals)), float(max(vals)))
