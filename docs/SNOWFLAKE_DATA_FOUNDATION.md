# Snowflake Data Foundation (Phase 2)

Synthetic automotive customer-alert dataset, scripts to build it, and the Snowflake Explorer.
No Cortex, no paid services, no API key. All data is fictional.

## 1. Run order

```powershell
.\.venv\Scripts\Activate.ps1
python scripts/check_snowflake.py --metadata        # 0. real login + metadata (read-only)
python scripts/setup_snowflake.py                   # dry run: shows the plan, connects to nothing
python scripts/setup_snowflake.py --step all --execute   # 1. 01 -> 02 -> 03 -> 04
```

Or paste each file from `sql/` into a Snowsight worksheet and "Run all", in order:

| File | Purpose | Changes data? |
|---|---|---|
| `sql/01_database_setup.sql` | database (only if missing), 4 schemas, tables, staging view | creates objects |
| `sql/02_sample_data.sql` | clean deterministic baseline: 24 products, 2,000 customers, 15,000 alerts, fact load, declared mapping | truncates and reloads sample tables |
| `sql/03_inject_dq_defects.sql` | controlled defects, fact reload, defect register | modifies sample rows |
| `sql/04_verification.sql` | PASS/FAIL checks | read-only |
| `sql/05_handoff_artifacts.sql` | `GOVERNANCE.HANDOFF_ARTIFACT`, where Save Result stores a Snowflake copy (see `docs/CLAUDE_HANDOFF.md`) | creates a table; it holds your saved work and is **never dropped by reset** |
| `sql/99_reset_sample_objects.sql` | drops the 7 sample objects | **deletes**, gated |

Set the target database in the first statement of each file (`SET COPILOT_DB = '...'`, default
`AI_ENGINEERING_DB`). The CLI uses `--database` or `SNOWFLAKE_DATABASE` instead.

## 2. Rules the scripts follow (enforced by tests)

- Run under **your current role**. No `USE ROLE`, no `ACCOUNTADMIN`, no `GRANT`/`REVOKE`, no
  account-level objects, no Cortex, no `DROP DATABASE/SCHEMA`.
- The database is created only if it does not exist; schemas and tables use `IF NOT EXISTS`.
- Every object carries the comment marker `COPILOT_SYNTHETIC_SAMPLE`. Before truncating or dropping,
  the CLI refuses if an object with a sample name exists **without** the marker (not ours).
- Deterministic: values derive from `HASH(row number, tag)`; no `RANDOM()`, no clock dependence in 02.
- The Streamlit app stays SELECT-only. Scripts that change data run only from the CLI with `--execute`.

## 3. Data model

```
RAW.PRODUCT (PRODUCT_ID)  <-- RAW.CUSTOMER (CUSTOMER_ID, PRODUCT_ID) <-- RAW.CUSTOMER_ALERT (ALERT_ID, CUSTOMER_ID)
                                         \                                   /
                                  STAGING.STG_CUSTOMER_ALERT  (view, LEFT JOINs)
                                                   |
                                  ANALYTICS.FACT_CUSTOMER_ALERT  (one row per alert, enriched)
GOVERNANCE.DQ_DEFECT_LOG          injected defects and their measured counts
GOVERNANCE.SOURCE_TO_TARGET_MAP   declared column mapping for the fact load
```

PRIMARY KEY constraints are informational in Snowflake (not enforced), which is what allows the
duplicate-key defect. Synthetic markers: emails use `example.com`, VINs start with `SYN`, model
names are invented.

## 4. Controlled defects (`03_inject_dq_defects.sql`)

| Code | Where | Type | Rule |
|---|---|---|---|
| D01 | RAW.CUSTOMER.EMAIL | NULL_VALUE | `EMAIL IS NULL` |
| D02 | RAW.CUSTOMER.CUSTOMER_ID | DUPLICATE_KEY | extra rows per key |
| D03 | RAW.CUSTOMER_ALERT.CUSTOMER_ID | ORPHAN_REFERENCE | no matching customer |
| D04 | RAW.CUSTOMER_ALERT.SEVERITY | INVALID_DOMAIN | not LOW/MEDIUM/HIGH/CRITICAL |
| D05 | RAW.CUSTOMER_ALERT.RESOLVED_TS | TEMPORAL_ORDER | resolved before raised |
| D06 | RAW.CUSTOMER_ALERT.ODOMETER_KM | INVALID_RANGE | negative |
| D07 | RAW.CUSTOMER_ALERT.ALERT_TS | FUTURE_DATE | later than now |
| D08 | RAW.CUSTOMER.COUNTRY_CODE | INVALID_DOMAIN | not one of 8 codes |
| D09 | RAW.CUSTOMER_ALERT.RESOLVED_TS | INCONSISTENT_STATE | resolved/closed but no timestamp |
| D10-D13 | ANALYTICS.FACT_CUSTOMER_ALERT | derived | downstream symptoms of D02, D03, D05, D04 (`ROOT_CAUSE_CODE`) |

Counts in the register are **measured from the data after injection**. `04_verification.sql`
recounts each rule and fails if the register has drifted.

## 5. Source-to-target discovery (Explorer)

Each edge states its evidence: `view_definition` (parsed with SQLGlot from the view SQL held by
Snowflake, high confidence), `declared_mapping` (read from `GOVERNANCE.SOURCE_TO_TARGET_MAP`, which
the setup script authors; it is documentation and is not verified against load code), and
`name_match` (weak guess from identical `*_ID` names). Table-to-table load logic (the
`INSERT ... SELECT` into the fact) is not discoverable from INFORMATION_SCHEMA; only the declared
mapping covers it.

## 6. "Not found" versus "insufficient privileges"

Snowflake answers *"Object ... does not exist or not authorized"* (error 002003) for objects that are
missing **and** for objects the role cannot see; it does not say which. The tooling labels these
**`not_found`** and keeps `permission` for genuine *"Insufficient privileges"* errors (the exact
Snowflake text is always shown). The Explorer treats the optional sample objects
(`GOVERNANCE.DQ_DEFECT_LOG`, `GOVERNANCE.SOURCE_TO_TARGET_MAP`) as informational notes when absent, and
tells you whether the synthetic sample dataset was detected (by its `COPILOT_SYNTHETIC_SAMPLE` comment).
With an admin role such as ACCOUNTADMIN, `not_found` almost always means "not created yet".

**Name collisions.** If tables with our names already exist without our marker (for example hand-made
`RAW.CUSTOMER`), `setup_snowflake.py` refuses in every step that could be affected (01, 02, 03 and
reset), changes nothing, and suggests a separate database:
`python scripts/setup_snowflake.py --database COPILOT_SAMPLE_DB --step all --execute`.

## 6a. Insufficient privileges

The Explorer and the CLI print Snowflake's **exact** error text and the failing section. Minimum needs:

| Action | Privilege on your role |
|---|---|
| Run anything | USAGE on a warehouse |
| Explore | USAGE on the database and schemas; SELECT on tables for exact `COUNT(*)` (the metadata row count needs none) |
| Run 01 when the database exists | CREATE SCHEMA on the database (or the four schemas exist with CREATE TABLE and CREATE VIEW on each) |
| Run 01 when the database is missing | CREATE DATABASE on the account |
| Run 02/03 | INSERT, UPDATE, DELETE, TRUNCATE on the sample tables (granted automatically if your role created them) |

**Workarounds that need no elevated access** (we never switch roles or ask for admin rights):

1. **Use a database your role can already write to**: `--database YOUR_DB` or `SNOWFLAKE_DATABASE`.
   Typical error: `Insufficient privileges to operate on database 'X'`.
2. **Use a different role you already hold** by setting `SNOWFLAKE_ROLE` in `.env` (or `role` in
   `connections.toml`). Prefer a role that owns a sandbox database over a powerful admin role.
3. **Explore without writing**: if only SELECT is available, skip 01-03 and point the Explorer at an
   existing database; it shows whatever your role can see.
4. **If nobody can grant anything**, the Explorer still works against any visible database;
   only the synthetic dataset is unavailable.
5. **Optional, for an administrator to run if they choose** (the project never runs or requests it):

   ```sql
   -- example for a sandbox database MY_DB and role MY_ROLE
   GRANT USAGE ON DATABASE MY_DB TO ROLE MY_ROLE;
   GRANT CREATE SCHEMA ON DATABASE MY_DB TO ROLE MY_ROLE;
   GRANT USAGE ON WAREHOUSE MY_WH TO ROLE MY_ROLE;
   ```

## 6b. Use a sandbox role instead of ACCOUNTADMIN (recommended, optional)

Nothing here needs ACCOUNTADMIN; the app and CLI warn when the session's role is ACCOUNTADMIN,
SECURITYADMIN or ORGADMIN. The sandbox role is created **once, on explicit request**, by a dedicated
script that is separate from the sample-data scripts (which never grant anything).

**Option A: script (used for this project)**

```powershell
python scripts/create_sandbox_role.py              # dry run: prints the 7 statements, changes nothing
python scripts/create_sandbox_role.py --execute    # needs ACCOUNTADMIN or SECURITYADMIN as the current role
```

It creates `COPILOT_SANDBOX`, grants it to the connected user, grants `USAGE` on the configured
warehouse, and transfers **ownership** of the sample database (its tables, views, schemas, then the
database) to the role. Nothing is granted to any other role; no `CREATE DATABASE` or account privilege
is given. It refuses if the database holds any object not marked `COPILOT_SYNTHETIC_SAMPLE`. It is safe to re-run.
Its result on this project: the role held ownership of the database, 5 schemas, 6 tables and 1 view, plus
`USAGE` on the warehouse.

**Option B: the same thing by hand in Snowsight** (as ACCOUNTADMIN; replace `<YOUR_USER>`):

```sql
CREATE ROLE IF NOT EXISTS COPILOT_SANDBOX;
GRANT ROLE COPILOT_SANDBOX TO USER <YOUR_USER>;
GRANT USAGE ON WAREHOUSE AI_WH TO ROLE COPILOT_SANDBOX;
-- tables and views first, the database last, so each step stays permitted for the administrator
GRANT OWNERSHIP ON ALL TABLES  IN DATABASE COPILOT_SAMPLE_DB TO ROLE COPILOT_SANDBOX COPY CURRENT GRANTS;
GRANT OWNERSHIP ON ALL VIEWS   IN DATABASE COPILOT_SAMPLE_DB TO ROLE COPILOT_SANDBOX COPY CURRENT GRANTS;
GRANT OWNERSHIP ON ALL SCHEMAS IN DATABASE COPILOT_SAMPLE_DB TO ROLE COPILOT_SANDBOX COPY CURRENT GRANTS;
GRANT OWNERSHIP ON DATABASE COPILOT_SAMPLE_DB TO ROLE COPILOT_SANDBOX COPY CURRENT GRANTS;
```

**Then switch the app to the role** by editing your local `.env` (the project cannot and should not edit it):

```
SNOWFLAKE_ROLE=COPILOT_SANDBOX
SNOWFLAKE_DATABASE=COPILOT_SAMPLE_DB
```

and verify (both read-only): `python scripts/check_snowflake.py --metadata` and
`python scripts/setup_snowflake.py --step 04 --execute`. Expected: `role: COPILOT_SANDBOX`, no role warning,
7 objects, 28 PASS rows.

**Secondary roles (important).** By default Snowflake also activates *all* of a user's other roles in a
session, so a session that names `COPILOT_SANDBOX` could still carry ACCOUNTADMIN's privileges.
Whenever `SNOWFLAKE_ROLE` is set, the service runs `USE SECONDARY ROLES NONE` right after connecting, so the
named role is the only source of privileges. Measured effect: with the fix, `AI_ENGINEERING_DB` (owned by
ACCOUNTADMIN) disappears from the session's visible databases. Public Snowflake databases and your personal
`USER$` database remain visible; they are not controlled by this role.

**Undo** (as ACCOUNTADMIN): `GRANT OWNERSHIP ON ALL TABLES|VIEWS|SCHEMAS IN DATABASE COPILOT_SAMPLE_DB TO ROLE ACCOUNTADMIN COPY CURRENT GRANTS;`,
then `GRANT OWNERSHIP ON DATABASE COPILOT_SAMPLE_DB TO ROLE ACCOUNTADMIN COPY CURRENT GRANTS;`, then `DROP ROLE COPILOT_SANDBOX;`.

**Limits.** This role cannot create new databases. If you need a second sample database as this role,
an administrator would have to grant `CREATE DATABASE ON ACCOUNT`; that is deliberately not included.

## 7. Authentication error `390190` (SAML Identity Provider)

Seen when `SNOWFLAKE_AUTHENTICATOR=externalbrowser`: the account has no SAML/SSO identity provider
configured, so browser SSO cannot work. This is an authentication setup issue, not a privilege
issue. Fixes you can make yourself, without admin help:

- Set `SNOWFLAKE_AUTHENTICATOR=snowflake` and provide `SNOWFLAKE_USER` / `SNOWFLAKE_PASSWORD` in your
  local `.env` (never in chat or Git); trial accounts normally use password login.
- Or define a named connection in `~\.snowflake\connections.toml` and set
  `SNOWFLAKE_CONNECTION_NAME` (this also allows key-pair auth via `private_key_file`; untested here).

Then run `python scripts/check_snowflake.py --metadata`.

## 8. Reset

```powershell
python scripts/setup_snowflake.py --step reset --execute --confirm-reset DELETE-SAMPLE-OBJECTS
```

Without the exact phrase the CLI refuses before connecting; in Snowsight the script's first
statement fails with "Division by zero" unless `CONFIRM_RESET` is edited. It drops only the seven
sample objects listed in the script header, never the database or schemas. Dropped tables can be
recovered with `UNDROP TABLE` within your Time Travel retention.

## 9. Known limitations

- The SQL scripts have been **parsed** (SQLGlot, Snowflake dialect) and policy-checked, but whether
  they **execute** correctly in Snowflake depends on a successful live run (`--step all --execute`),
  which has not happened yet.
- Metadata row counts come from INFORMATION_SCHEMA and can lag; use exact counts when it matters.
- INFORMATION_SCHEMA shows only objects visible to the role; an empty result can mean "no such
  object" or "not visible".
- Lineage is limited to views, the declared mapping and name matching.
