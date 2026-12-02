"""Run the Phase 2 SQL scripts against Snowflake from the command line.

DEFAULT IS A DRY RUN: nothing connects and nothing changes. Add --execute to run.

Examples (project root, venv active):
    python scripts/setup_snowflake.py                           # dry run of steps 01-04
    python scripts/setup_snowflake.py --step 01 --execute       # create objects
    python scripts/setup_snowflake.py --step all --execute      # 01, 02, 03, 04, 05 in order
    python scripts/setup_snowflake.py --step 05 --execute       # only the saved-handoff table
    python scripts/setup_snowflake.py --step 04 --execute       # verification only (read-only)
    python scripts/setup_snowflake.py --step reset --execute --confirm-reset DELETE-SAMPLE-OBJECTS

The scripts run under the role of your configured connection. They never switch role, never
grant privileges, and never use Cortex. Exit codes: 0 ok, 1 failure, 2 not configured/usage,
3 verification reported FAIL.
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
from copilot.services.snowflake_service import SnowflakeService, SnowflakeServiceError  # noqa: E402
from copilot.services.sql_script_service import (  # noqa: E402
    PREFLIGHT_STEPS, RESET_PHRASE, SCRIPT_FILES, ScriptExecutionError, check_script_safety,
    find_foreign_objects, load_script, run_step,
)
from copilot.services.snowflake_service import privileged_role_warning  # noqa: E402
from copilot.utils.validators import is_valid_identifier  # noqa: E402

SQL_DIR = ROOT / "sql"
PERMISSION_HELP = ("See docs/SNOWFLAKE_DATA_FOUNDATION.md, section 'Insufficient privileges', for "
                   "workarounds that do not need elevated access.")


def print_table(columns, rows, limit=60):
    widths = [min(60, max([len(str(c))] + [len(str(r[i])) for r in rows[:limit]])) for i, c in enumerate(columns)]
    print("  " + "  ".join(str(c).ljust(w) for c, w in zip(columns, widths)))
    for r in rows[:limit]:
        print("  " + "  ".join(str(v)[:w].ljust(w) for v, w in zip(r, widths)))
    if len(rows) > limit:
        print(f"  ... {len(rows) - limit} more rows")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--step", default="all", choices=["01", "02", "03", "04", "05", "reset", "all"])
    ap.add_argument("--database", help="Target database (default: SNOWFLAKE_DATABASE from .env)")
    ap.add_argument("--execute", action="store_true", help="Actually run against Snowflake (default: dry run)")
    ap.add_argument("--confirm-reset", default="", help=f"Must equal {RESET_PHRASE} to run --step reset")
    args = ap.parse_args(argv)

    settings = load_settings()
    database = (args.database or settings.snowflake.database or "").strip()
    steps = ["01", "02", "03", "04", "05"] if args.step == "all" else [args.step]

    if not database or not is_valid_identifier(database):
        print("ERROR: provide --database (or SNOWFLAKE_DATABASE in .env) as a simple identifier.")
        return 2

    # Load and policy-check every script first (also in dry-run).
    plan = {}
    for step in steps:
        statements = load_script(step, SQL_DIR)
        problems = check_script_safety(statements, allow_drop=(step == "reset"))
        if problems:
            print(f"ERROR: {SCRIPT_FILES[step]} violates script policy:")
            for p in problems:
                print("  -", p)
            return 1
        plan[step] = statements

    print(f"Target database: {database.upper()}   mode: {'EXECUTE' if args.execute else 'DRY RUN'}")
    for step, statements in plan.items():
        verbs = {}
        for s in statements:
            verbs[s.verb] = verbs.get(s.verb, 0) + 1
        print(f"  {SCRIPT_FILES[step]}: {len(statements)} statements  " +
              ", ".join(f"{v}x{n}" for v, n in sorted(verbs.items())))

    if "reset" in steps:
        print("\n!!! RESET WILL DROP THESE SAMPLE OBJECTS (and their data):")
        print("    STG_CUSTOMER_ALERT, FACT_CUSTOMER_ALERT, CUSTOMER_ALERT, CUSTOMER, PRODUCT, "
              "DQ_DEFECT_LOG, SOURCE_TO_TARGET_MAP")
        if args.execute and args.confirm_reset != RESET_PHRASE:
            print(f"\nREFUSING: pass --confirm-reset {RESET_PHRASE} to proceed.")
            return 2

    if not args.execute:
        print("\nDry run only. Re-run with --execute to apply. No connection was made.")
        return 0

    service = SnowflakeService(settings)
    audit = AuditService(settings.audit_dir)
    if not service.is_configured:
        print("\nNOT CONFIGURED. Missing: " + ", ".join(settings.snowflake.missing_fields()))
        return 2

    verification_failed = False
    try:
        if any(s in steps for s in PREFLIGHT_STEPS):
            foreign = find_foreign_objects(service, database.upper())
            if foreign:
                print("\nREFUSING: these objects already exist but are NOT marked as COPILOT_SYNTHETIC_SAMPLE,")
                print("so they are not ours. Nothing was created, truncated, modified or dropped:")
                for f in foreign:
                    print("  -", f)
                print("\nYour existing tables are untouched. Use a different database to avoid the clash, e.g.:")
                print("  python scripts/setup_snowflake.py --database COPILOT_SAMPLE_DB --step all --execute")
                return 1
        with service.connection() as conn:
            try:
                role_note = privileged_role_warning(service.current_context(conn=conn).get("role"))
            except SnowflakeServiceError:
                role_note = ""
            if role_note:
                print("\nWARNING:", role_note)
            for step in steps:
                print(f"\n== {SCRIPT_FILES[step]}")
                res = run_step(
                    conn, step, plan[step], database,
                    confirm_reset=args.confirm_reset if step == "reset" else None,
                    progress=lambda st, s, msg: print(f"  [{s.index:>2}] line {s.line:<4} {s.verb:<8} {msg}"
                                                      if msg != "ok" else f"  [{s.index:>2}] line {s.line:<4} {s.verb:<8} ok"))
                audit.record("scripts", f"setup_step_{step}", STATUS_SUCCESS, res.seconds * 1000)
                print(f"  done: {res.executed} executed, {res.skipped} skipped, {res.seconds:.1f}s")
                for summary, cols, rows in res.result_sets:
                    print(f"\n  result of: {summary}")
                    print_table(cols, rows)
                    if "STATUS" in [str(c).upper() for c in cols]:
                        idx = [str(c).upper() for c in cols].index("STATUS")
                        if any(r[idx] == "FAIL" for r in rows):
                            verification_failed = True
    except ScriptExecutionError as exc:
        audit.record("scripts", f"setup_step_{exc.step}", STATUS_FAILURE, 0, exc.category)
        print(f"\nFAILED in {SCRIPT_FILES[exc.step]}, statement {exc.statement.index} "
              f"(line {exc.statement.line}, {exc.statement.verb}), category={exc.category}")
        print(f"Snowflake said: {exc.message}")
        if exc.category == "permission":
            print(PERMISSION_HELP)
        return 1
    except SnowflakeServiceError as exc:
        audit.record("scripts", "setup_connect", STATUS_FAILURE, 0, exc.error_category)
        print(f"\nFAILED ({exc.error_category}): {exc.message}")
        if exc.error_category == "permission":
            print(PERMISSION_HELP)
        return 1

    if verification_failed:
        print("\nVERIFICATION REPORTED FAIL rows.")
        return 3
    print("\nAll requested steps completed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
