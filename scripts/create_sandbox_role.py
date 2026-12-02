"""Create the least-privilege sandbox role and hand it the sample database (one-time, opt-in).

DEFAULT IS A DRY RUN. Add --execute to apply. Run it while connected as ACCOUNTADMIN or SECURITYADMIN
(your current default role is used; nothing is switched).

    python scripts/create_sandbox_role.py                 # dry run: prints the plan only
    python scripts/create_sandbox_role.py --execute

What it does, and only this:
  * creates role COPILOT_SANDBOX (if missing) and grants it to the connected user
  * grants USAGE on the configured warehouse to that role
  * transfers OWNERSHIP of the sample database, its schemas, tables and views to that role
It grants nothing to any other role, and does NOT grant CREATE DATABASE or any account privilege.
It refuses if the database contains any table/view that is not marked COPILOT_SYNTHETIC_SAMPLE.

Undo (as ACCOUNTADMIN):  GRANT OWNERSHIP ON DATABASE <db> TO ROLE ACCOUNTADMIN COPY CURRENT GRANTS;
                         (repeat for ALL SCHEMAS/TABLES/VIEWS IN DATABASE), then DROP ROLE COPILOT_SANDBOX;
Exit codes: 0 ok, 1 failure/refused, 2 usage or not configured.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

from config.settings import load_settings  # noqa: E402
from copilot.services.audit_service import AuditService, STATUS_FAILURE, STATUS_SUCCESS  # noqa: E402
from copilot.services.role_setup_service import (  # noqa: E402
    ADMIN_ROLES, DEFAULT_DATABASE, DEFAULT_ROLE, build_statements, check_statements,
)
from copilot.services.snowflake_service import (  # noqa: E402
    SnowflakeService, SnowflakeServiceError, classify_exception,
)
from copilot.services.sql_script_service import SAMPLE_MARKER  # noqa: E402
from copilot.utils.validators import quote_identifier  # noqa: E402


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--role", default=DEFAULT_ROLE)
    ap.add_argument("--database", default=DEFAULT_DATABASE)
    ap.add_argument("--warehouse", help="default: SNOWFLAKE_WAREHOUSE from .env")
    ap.add_argument("--execute", action="store_true")
    args = ap.parse_args(argv)

    settings = load_settings()
    warehouse = (args.warehouse or settings.snowflake.warehouse or "").strip()
    service = SnowflakeService(settings)
    audit = AuditService(settings.audit_dir)
    if not warehouse:
        print("ERROR: pass --warehouse or set SNOWFLAKE_WAREHOUSE in .env.")
        return 2

    try:  # validate shape with a placeholder user first (also used for the dry run)
        plan = build_statements(args.role, args.database, warehouse, "<CURRENT_USER>")
    except ValueError as exc:
        print("ERROR:", exc)
        return 2
    problems = check_statements(plan, args.role, args.database)
    if problems:
        print("ERROR: internal policy check failed:", *problems, sep="\n  ")
        return 1

    print(f"Sandbox role setup   mode: {'EXECUTE' if args.execute else 'DRY RUN'}")
    print(f"  role={args.role.upper()}  database={args.database.upper()}  warehouse={warehouse.upper()}")
    for i, s in enumerate(plan, 1):
        print(f"  [{i}] {s}")
    if not args.execute:
        print("\nDry run only; nothing was changed. Re-run with --execute to apply.")
        return 0
    if not service.is_configured:
        print("\nNOT CONFIGURED. Missing: " + ", ".join(settings.snowflake.missing_fields()))
        return 2

    db = quote_identifier(args.database.upper())
    try:
        with service.connection() as conn:
            ctx = service.current_context(conn=conn)
            user_res = service.run_metadata_query("SELECT CURRENT_USER()", conn=conn)
            user = user_res.rows[0][0]
            print(f"\nConnected as role {ctx['role']}.")
            if str(ctx["role"]).upper() not in ADMIN_ROLES:
                print(f"REFUSING: this one-time action needs {' or '.join(ADMIN_ROLES)}; current role is {ctx['role']}.")
                return 1

            # Safety: only hand over a database that contains nothing but our synthetic sample objects.
            objs = service.run_metadata_query(
                f"SELECT TABLE_SCHEMA, TABLE_NAME, COMMENT FROM {db}.INFORMATION_SCHEMA.TABLES "
                f"WHERE TABLE_SCHEMA <> 'INFORMATION_SCHEMA'", conn=conn).rows
            foreign = [f"{r[0]}.{r[1]}" for r in objs if SAMPLE_MARKER not in (r[2] or "")]
            if foreign:
                print(f"REFUSING: {args.database.upper()} contains objects that are not marked {SAMPLE_MARKER}:")
                print("  " + ", ".join(foreign))
                print("Ownership of nothing was changed.")
                return 1
            print(f"Database {args.database.upper()} holds {len(objs)} objects, all marked as sample. Proceeding.")

            statements = build_statements(args.role, args.database, warehouse, user)
            assert not check_statements(statements, args.role, args.database)
            cur = conn.cursor()
            try:
                for i, s in enumerate(statements, 1):
                    shown = s.replace(f'"{user}"', "<CURRENT_USER>")
                    try:
                        cur.execute(s)
                    except Exception as exc:
                        err = classify_exception(exc)
                        audit.record("scripts", "sandbox_role", STATUS_FAILURE, 0, err.error_category)
                        print(f"  [{i}] FAILED: {shown}\n      Snowflake said: {err.message}")
                        print("      Earlier steps stay applied; the script is safe to re-run after fixing the cause.")
                        return 1
                    print(f"  [{i}] ok: {shown}")
                cur.execute(f"SHOW GRANTS TO ROLE {quote_identifier(args.role.upper())}")
                cols = [d[0].lower() for d in cur.description]
                rows = cur.fetchall()
            finally:
                cur.close()
    except SnowflakeServiceError as exc:
        audit.record("scripts", "sandbox_role", STATUS_FAILURE, 0, exc.error_category)
        print(f"\nFAILED ({exc.error_category}): {exc.message}")
        return 1

    pi, ni, ti = cols.index("privilege"), cols.index("name"), cols.index("granted_on")
    print(f"\nPrivileges now held by {args.role.upper()} (from Snowflake):")
    for r in rows:
        print(f"  {r[pi]:<10} on {r[ti]:<10} {r[ni]}")
    audit.record("scripts", "sandbox_role", STATUS_SUCCESS, 0)
    print(f"\nDone. Next: set SNOWFLAKE_ROLE={args.role.upper()} and SNOWFLAKE_DATABASE={args.database.upper()} in .env,")
    print("then verify with: python scripts/check_snowflake.py --metadata")
    return 0


if __name__ == "__main__":
    sys.exit(main())
