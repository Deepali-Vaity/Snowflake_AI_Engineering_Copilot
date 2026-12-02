# Architecture

The application is a Streamlit front end over plain Python services. **There is no AI API**: runtime AI is a manual Claude Enterprise handoff
(the app writes a prompt, a person pastes it into Claude and pastes the reply back; the app validates it).

```mermaid
flowchart LR
    U[User] --> UI[Streamlit pages: app.py + copilot/ui]
    UI --> BS[bootstrap.build_services: one shared service set]
    subgraph Shared services
        CFG[config/settings.py] --- SF[SnowflakeService: one connection policy, timeout, row cap]
        SF --- VAL[sql_validator + safe_sql: AST read-only guard]
        AUD[AuditService: metadata only] --- PS[PromptService + HandoffCenterService]
        PS --- FS[FileService: untrusted uploads] --- RED[utils/redaction]
    end
    BS --> Shared
    BS --> M1[SQL Developer / Optimizer / Review]
    BS --> M2[ETL Documentation: etl_lineage, etl_mapping, etl_document]
    BS --> M3[Data Quality and RCA: dq_engine, rca_engine]
    BS --> M4[SQL Migration: migration_engine]
    BS --> M5[Log Analyzer: log_analyzer]
    BS --> M6[Test Generator: testgen_engine]
    BS --> ORCH[Orchestrator: workflow_engine + workflow_tools]
    ORCH -->|calls| M1 & M2 & M3 & M4 & M5 & M6
    M1 & M2 & M3 & M4 & M5 & M6 -->|metadata + approved SELECT only| SNOW[(Snowflake trial)]
    PS <-->|copy / paste by a person| CL[Claude Enterprise UI]
```

## Result provenance (always labelled in the UI and in reports)

| Label | Meaning |
|---|---|
| Actual Snowflake result | Returned by Snowflake (metadata, EXPLAIN, query history, DQ counts) |
| Deterministic application result | Computed by fixed rules (parsing, lineage, hypotheses, generated tests) |
| MANUALLY PROVIDED CLAUDE RESPONSE | Text a person pasted; validated for structure, never trusted as fact |
| Fixture / mock | Hand-written data in `tests/` and `data/sample_responses/`; always marked "not Claude output" |

## Layers

* `config/settings.py` - environment-driven settings; the password never appears in `repr` or `safe_dict`.
* `copilot/services/` - one class or module per capability; dependencies are injected so tests use fakes.
* `copilot/ui/` - Streamlit pages; they call services only.
* `copilot/bootstrap.py` - the single factory used by `app.py` and the tests.
* `sql/` - Snowflake setup scripts (sample data, controlled defects, artifact table); `scripts/` - setup, role creation, connectivity check.

## Execution rules

Only a single read-only SELECT validated by two independent AST guards (`sql_validator.validate_sql`, `safe_sql.validate_read_only_sql`) can run.
Anything else (DDL, DML, grants, multi-statement, state-changing `SYSTEM$` functions) is refused before a connection is opened. The only app code that writes to
Snowflake is `snowflake_artifact_store.py` (one fixed MERGE, user-triggered, optional).
