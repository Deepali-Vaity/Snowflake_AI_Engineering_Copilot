# Snowflake AI Engineering Copilot

A modular Streamlit workbench for Snowflake engineering: SQL development and optimization, ETL documentation, data quality and root-cause analysis, legacy SQL migration,
log analysis, test generation and a workflow orchestrator.

## AI mode: MANUAL HANDOFF (no API, no API key, no paid model)

The application never calls an AI service. For AI reasoning it **builds a prompt**, you **paste it into Claude Enterprise**, you **paste the reply back**, and the app **validates** it
(handoff id, sections, end marker, SQL parsing, unsupported claims). Every result is labelled as one of: *actual Snowflake result*, *deterministic application result*,
*MANUALLY PROVIDED CLAUDE RESPONSE*, or *fixture*. Always review generated SQL and documents before use or before sharing them (they may contain your SQL, names and sample rows).

## Modules (sidebar)

| Page | What it does | Doc |
|---|---|---|
| Snowflake Explorer | Real metadata, row counts, evidence-labelled lineage | [docs/SNOWFLAKE_DATA_FOUNDATION.md](docs/SNOWFLAKE_DATA_FOUNDATION.md) |
| Claude Handoff Center | 10 prompt templates, reply validation, artifact storage | [docs/CLAUDE_HANDOFF.md](docs/CLAUDE_HANDOFF.md) |
| SQL Developer | Metadata-driven prompts, static analysis, approved read-only SELECT | [docs/SQL_DEVELOPER.md](docs/SQL_DEVELOPER.md) |
| SQL Optimizer | AST analysis, EXPLAIN, query-history measurement, report | [docs/SQL_OPTIMIZER.md](docs/SQL_OPTIMIZER.md) |
| ETL Documentation | Inferred source-to-target mapping, Markdown / Excel / SQL exports | [docs/ETL_DOCUMENTATION.md](docs/ETL_DOCUMENTATION.md) |
| Data Quality & RCA | 8 rule types, SELECT-only runs, stored results, evidence, hypotheses, reports | below |
| SQL Migration | Oracle / T-SQL / MySQL / PostgreSQL to Snowflake (draft + warnings + handoff) | below |
| Log Analyzer | TXT / LOG / CSV, 10 categories by rules, redaction, timeline, RCA report | below |
| Test Generator | Deterministic cases in 10 categories, Claude cases parser, status marking, CSV/Excel | below |
| Agent Orchestrator | 7 workflows, approvals, step tracking, end-to-end demo | [docs/DEMO_WORKFLOW.md](docs/DEMO_WORKFLOW.md) |
| Audit History / Settings | Metadata-only audit trail; read-only configuration | |

**Data Quality & RCA**: rule types `NOT_NULL`, `UNIQUE`, `ACCEPTED_VALUES`, `REFERENTIAL_INTEGRITY`, `MIN_MAX_RANGE`, `DATE_VALIDITY`, `ROW_COUNT_RECONCILIATION`, `SOURCE_TARGET_RECONCILIATION`.
Each rule is validated, turned into a SELECT, checked by the AST guard and run; results (rule, table, column, total/failed/passed rows, failure %, timestamp, status) are kept in
`outputs/dq_results/`. RCA lists observed evidence, *potential* causes (never confirmed by the app), missing evidence and proposed (non-destructive) actions; export CSV, Markdown, Excel.
**SQL Migration**: a SQLGlot draft is never reported as a successful migration; semantic differences become manual-review warnings. **Log Analyzer**: logs are untrusted, redacted and
never executed. **Test Generator**: every case starts `NOT_RUN` with no actual result.

## Quick start (Windows, PowerShell)

```powershell
python -m venv .venv ; .\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env          # then edit .env (never commit it; no AI keys are needed)
python -m compileall -q . -x "[\\/]\.venv[\\/]"
python -m pytest -v                  # unit tests: no network, no credentials
python -m streamlit run app.py
```
Snowflake setup (sample data, controlled defects, optional least-privilege role) and live checks: [docs/SNOWFLAKE_DATA_FOUNDATION.md](docs/SNOWFLAKE_DATA_FOUNDATION.md),
[docs/INTEGRATION_TESTING.md](docs/INTEGRATION_TESTING.md). If a login fails with a 404, check `SNOWFLAKE_ACCOUNT` and stale terminal variables (`Remove-Item Env:SNOWFLAKE_*`).

## Safety model

Single read-only SELECT only, validated by two AST guards before any connection; DDL/DML are never executed by the app; execution needs your approval; audit holds metadata only;
uploads, logs and pasted replies are untrusted. Details and open items: [docs/SECURITY.md](docs/SECURITY.md), [docs/KNOWN_LIMITATIONS.md](docs/KNOWN_LIMITATIONS.md),
architecture and diagram: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Samples

`sql/` (setup scripts), `data/sample_sql/` (flawed, slow and ETL samples), `data/sample_logs/` (job log, query-history CSV), `data/sample_responses/` (hand-written reply fixtures,
**not Claude output**). All data is synthetic.
