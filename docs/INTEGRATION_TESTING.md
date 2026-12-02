# Integration testing

## Unit tests (no network, no credentials, no `.env`)

```powershell
python -m compileall -q . -x "[\\/]\.venv[\\/]"
python -m pytest -v
```
They use fake Snowflake connectors (`tests/fake_snowflake.py`, `tests/scripted.py`) and drive the real `app.py` headlessly with `COPILOT_DISABLE_DOTENV=1`.

## Live checks against the Snowflake trial (read-only)

Prerequisites: the sample data and defects are loaded (`python scripts/setup_snowflake.py --database <DB> --step all --execute`, run by you), `.env` is configured, and a role with
SELECT on the sample database (see `scripts/create_sandbox_role.py`, dry run by default).

```powershell
Remove-Item Env:SNOWFLAKE_* -ErrorAction SilentlyContinue      # stale terminal variables override .env
python scripts/check_snowflake.py                              # real login attempt, exit 0 = ok
$env:COPILOT_INTEGRATION = "1"
python -m pytest -m integration -v                             # SELECT-only DQ checks compared with GOVERNANCE.DQ_DEFECT_LOG
```
The live tests assert that the real DQ counts equal the controlled defects written by the setup scripts (for example 30 NULL e-mails, 30 orphan alert keys, 30 invalid severities,
62 duplicated fact keys). Nothing is created, changed or deleted. Each DQ query scans a table, so on a large warehouse prefer a small sample database.

## What the live checks do not prove

Claude replies are never tested (there is no API): reply handling is tested with hand-written fixtures labelled "not Claude output". Timings on the small sample data are noise.
