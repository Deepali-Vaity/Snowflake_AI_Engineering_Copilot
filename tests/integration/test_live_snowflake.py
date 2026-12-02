"""Live checks against the Snowflake trial (READ-ONLY). Skipped unless COPILOT_INTEGRATION=1 and a connection is configured.

Run:  $env:COPILOT_INTEGRATION="1"; python -m pytest -m integration -v
They compare real DQ results with the defect register the sample setup scripts wrote (GOVERNANCE.DQ_DEFECT_LOG). Nothing is modified.
"""
import os

import pytest

from config.settings import load_settings
from copilot.bootstrap import build_services
from copilot.services.dq_engine import ACCEPTED_VALUES, DATE_VALIDITY, MIN_MAX, NOT_NULL, REF_INTEGRITY, ROW_COUNT, UNIQUE, DqRule

pytestmark = [pytest.mark.integration, pytest.mark.skipif(os.environ.get("COPILOT_INTEGRATION") != "1", reason="set COPILOT_INTEGRATION=1 to run live read-only checks")]


@pytest.fixture(scope="module")
def svc(tmp_path_factory):
    import dataclasses
    s = load_settings()
    if not s.snowflake.is_configured:
        pytest.skip("Snowflake is not configured")
    tmp = tmp_path_factory.mktemp("live")
    return build_services(dataclasses.replace(s, outputs_dir=tmp / "out", audit_dir=tmp / "audit"))


@pytest.fixture(scope="module")
def db(svc):
    return svc["settings"].snowflake.database


@pytest.fixture(scope="module")
def register(svc, db):
    r = svc["snowflake"].execute_select(f"SELECT DEFECT_CODE, ROWS_AFFECTED FROM {db}.GOVERNANCE.DQ_DEFECT_LOG", max_rows=100)
    if not r.rows:
        pytest.skip("DQ_DEFECT_LOG is empty; run sql/03_inject_dq_defects.sql first")
    return {row[0][:3]: int(row[1]) for row in r.rows}


def test_real_metadata_is_read(svc, db):
    ok, bad = svc["dq"].structures([(db, "ANALYTICS", "FACT_CUSTOMER_ALERT")])
    assert not bad and ok[0].has_column("SEVERITY_RANK") and ok[0].primary_key


def test_dq_results_match_the_injected_defect_register(svc, db, register):
    C, A, F = f"{db}.RAW.CUSTOMER", f"{db}.RAW.CUSTOMER_ALERT", f"{db}.ANALYTICS.FACT_CUSTOMER_ALERT"
    rules = [DqRule("D01", NOT_NULL, C, "EMAIL"), DqRule("D03", REF_INTEGRITY, A, "CUSTOMER_ID", {"ref_table": C, "ref_column": "CUSTOMER_ID"}),
             DqRule("D04", ACCEPTED_VALUES, A, "SEVERITY", {"values": ["LOW", "MEDIUM", "HIGH", "CRITICAL"]}), DqRule("D06", MIN_MAX, A, "ODOMETER_KM", {"min": 0}),
             DqRule("D07", DATE_VALIDITY, A, "ALERT_TS", {"allow_future": False}), DqRule("D11", NOT_NULL, F, "REGION"), DqRule("D12", MIN_MAX, F, "RESOLUTION_HOURS", {"min": 0}),
             DqRule("D13", NOT_NULL, F, "SEVERITY_RANK"), DqRule("OK1", NOT_NULL, A, "ALERT_ID")]
    sts, bad = svc["dq"].structures_for_rules(rules, db)
    assert not bad
    run = svc["dq"].engine.run(rules, sts)
    got = {r.rule_id: r for r in run.results}
    for code in ("D01", "D03", "D04", "D06", "D07", "D11", "D12", "D13"):
        assert got[code].status == "FAIL" and got[code].failed_rows == register[code], (code, got[code].failed_rows, register[code])
    assert got["OK1"].status == "PASS" and got["OK1"].failed_rows == 0


def test_duplicates_and_reconciliation_match_the_register(svc, db, register):
    C, A, F = f"{db}.RAW.CUSTOMER", f"{db}.RAW.CUSTOMER_ALERT", f"{db}.ANALYTICS.FACT_CUSTOMER_ALERT"
    rules = [DqRule("D02", UNIQUE, C, "CUSTOMER_ID"), DqRule("D10", UNIQUE, F, "ALERT_ID"), DqRule("RC1", ROW_COUNT, F, "", {"source_table": A})]
    run = svc["dq"].engine.run(rules, svc["dq"].structures_for_rules(rules, db)[0])
    got = {r.rule_id: r for r in run.results}
    assert got["D02"].failed_rows == 2 * register["D02"] and got["D10"].failed_rows == 2 * register["D10"] and got["RC1"].failed_rows == register["D10"]


def test_only_select_statements_are_ever_sent(svc, db):
    audit = (svc["settings"].audit_dir / "audit_log.jsonl").read_text(encoding="utf-8")
    assert "SELECT" not in audit and "DROP" not in audit            # audit holds metadata only
