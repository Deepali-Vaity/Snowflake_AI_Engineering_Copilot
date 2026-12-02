"""Fixtures for the ETL documentation tests. The reply builder produces hand-written TEST FIXTURES (not Claude output)."""
from config.settings import PROJECT_ROOT, load_settings
from copilot.services.artifact_service import ArtifactService
from copilot.services.audit_service import AuditService
from copilot.services.etl_documentation_service import EtlDocumentationService
from copilot.services.handoff_service import HandoffCenterService
from copilot.services.metadata_service import MetadataService
from copilot.services.prompt_builder import PromptBuilder
from copilot.services.prompt_service import PromptService
from copilot.services.response_validator import ResponseValidator
from copilot.services.snowflake_service import SnowflakeService
from copilot.services.sql_developer_service import SqlDeveloperService, TableRef
from tests.fake_snowflake import FakeConn
from tests.structures import all_structures

ENV = {"SNOWFLAKE_ACCOUNT": "a", "SNOWFLAKE_USER": "u", "SNOWFLAKE_PASSWORD": "pw", "SNOWFLAKE_ROLE": "R",
       "SNOWFLAKE_DATABASE": "COPILOT_SAMPLE_DB", "SNOWFLAKE_SCHEMA": "RAW"}
DB = "COPILOT_SAMPLE_DB"
TARGET = "ANALYTICS.FACT_CUSTOMER_ALERT"
COLS = ("ALERT_ID, CUSTOMER_ID, PRODUCT_ID, ALERT_TS, ALERT_DATE, ALERT_TYPE, SEVERITY, SEVERITY_RANK, ODOMETER_KM, STATUS, "
        "IS_RESOLVED, RESOLUTION_HOURS, COUNTRY_CODE, REGION, CUSTOMER_SEGMENT, MODEL_CODE, POWERTRAIN, SOURCE_SYSTEM")

FACT_LOAD = f"""TRUNCATE TABLE {TARGET};
INSERT INTO {TARGET} ({COLS})
SELECT a.ALERT_ID, a.CUSTOMER_ID, c.PRODUCT_ID, a.ALERT_TS, TO_DATE(a.ALERT_TS) AS alert_date, a.ALERT_TYPE,
  UPPER(TRIM(a.SEVERITY)),
  CASE UPPER(a.SEVERITY) WHEN 'CRITICAL' THEN 4 WHEN 'HIGH' THEN 3 WHEN 'MEDIUM' THEN 2 WHEN 'LOW' THEN 1 END,
  a.ODOMETER_KM, a.STATUS, a.STATUS IN ('RESOLVED', 'CLOSED'),
  DATEDIFF('minute', a.ALERT_TS, a.RESOLVED_TS) / 60.0, c.COUNTRY_CODE, c.REGION, c.CUSTOMER_SEGMENT, p.MODEL_CODE, p.POWERTRAIN,
  a.SOURCE_SYSTEM
FROM RAW.CUSTOMER_ALERT a
JOIN RAW.CUSTOMER c ON a.CUSTOMER_ID = c.CUSTOMER_ID
LEFT JOIN RAW.PRODUCT p ON c.PRODUCT_ID = p.PRODUCT_ID
WHERE a.ALERT_ID IS NOT NULL;"""


def build_etl(tmp_path, structures=None, **conn_kw):
    conn = FakeConn(structures if structures is not None else all_structures(), **conn_kw)
    sf = SnowflakeService(load_settings(env=ENV, load_dotenv_file=False), connect_fn=lambda **k: conn)
    audit = AuditService(tmp_path / "audit")
    hc = HandoffCenterService(PromptBuilder(PromptService(PROJECT_ROOT / "prompts")), ResponseValidator(),
                              ArtifactService(tmp_path / "out"), audit)
    sd = SqlDeveloperService(MetadataService(sf), sf, hc, audit)
    return EtlDocumentationService(sd, hc, audit), conn, audit


def prepare_fact(svc, sql=FACT_LOAD, **kw):
    return svc.prepare(sql, DB, "RAW", "Load alert facts for reporting.", kw.pop("existing", ""),
                       kw.pop("source", TableRef(DB, "RAW", "CUSTOMER_ALERT")), kw.pop("target", TableRef(DB, "ANALYTICS", "FACT_CUSTOMER_ALERT")), **kw)


def etl_reply(prompt, columns=("SEVERITY_RANK",), extra_rows=(), extra_text="", omit=(), disagreements="None", open_q=True):
    rows = "".join(f"| {c} | Ranks severity for reporting | Maps CRITICAL to 4 down to LOW to 1; other values give NULL | High | No |\n"
                   for c in columns) + "".join(f"| {r} | meaning | logic | Medium | Yes |\n" for r in extra_rows)
    parts = [f"HANDOFF-ID: {prompt.handoff_id}", "", "## Summary", "TEST FIXTURE (not Claude output)." + extra_text, "", "## Result", ""]
    sections = {
        "Transformation explanations": ("### Transformation explanations\n| Target column | Business meaning | Logic in plain words | Confidence | "
                                        "Needs confirmation |\n|---|---|---|---|---|\n" + rows),
        "Open questions": ("### Open questions\n- Should unknown severities be rejected? NEEDS CONFIRMATION\n" if open_q else "### Open questions\n"),
        "Edge cases and data quality risks": "### Edge cases and data quality risks\n- SEVERITY_RANK is NULL for values outside the four listed.\n",
        "Disagreements": f"### Disagreements\n- {disagreements}\n",
    }
    parts += [v for k, v in sections.items() if k not in omit]
    parts += ["", "## Assumptions", "- SEVERITY holds the four listed values NEEDS CONFIRMATION", "", "## Risks and Validation",
              "- Not executed.", "", "<<END-OF-RESPONSE>>", ""]
    return "\n".join(parts)
