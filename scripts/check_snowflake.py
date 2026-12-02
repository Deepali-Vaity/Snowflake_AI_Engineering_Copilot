"""Command-line Snowflake connectivity and metadata check (read-only).

Usage (from project root, venv active):
    python scripts/check_snowflake.py                # connection test
    python scripts/check_snowflake.py --metadata     # + schemas, tables, columns, row counts
    python scripts/check_snowflake.py --metadata --database MY_DB

Reads settings from .env / environment. Makes a REAL login attempt when configured.
Prints status only; never prints credentials.
Exit code: 0 = ok, 1 = failed, 2 = not configured.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

from config.settings import conflict_help, env_conflicts, load_settings  # noqa: E402
from copilot.services.audit_service import AuditService, STATUS_FAILURE, STATUS_SUCCESS  # noqa: E402
from copilot.services.metadata_service import MetadataService  # noqa: E402
from copilot.services.snowflake_service import SnowflakeService, privileged_role_warning  # noqa: E402

PERMISSION_HELP = "See docs/SNOWFLAKE_DATA_FOUNDATION.md ('Insufficient privileges') for workarounds."


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--metadata", action="store_true", help="also retrieve metadata for one database")
    ap.add_argument("--database", help="database to inspect (default: current/configured)")
    args = ap.parse_args(argv)

    stale = env_conflicts()
    if stale:
        print("WARNING:", conflict_help(stale), "\n")
    settings = load_settings()
    service = SnowflakeService(settings)
    audit = AuditService(settings.audit_dir)

    print("Snowflake connectivity check")
    for key, value in settings.safe_dict().items():
        if key.startswith("snowflake."):
            print(f"  {key}: {value}")

    if not service.is_configured:
        print("\nRESULT: NOT CONFIGURED. Missing: " + ", ".join(settings.snowflake.missing_fields()))
        print("Set values in .env (see .env.example).")
        return 2

    status = service.test_connection()
    audit.record("scripts", "connection_test", STATUS_SUCCESS if status.ok else STATUS_FAILURE,
                 status.duration_ms, status.error_category)
    if not status.ok:
        print(f"\nRESULT: FAILED ({status.error_category}): {status.message}")
        if status.error_category == "permission":
            print(PERMISSION_HELP)
        return 1
    print(f"\nRESULT: CONNECTED in {status.duration_ms:.0f} ms")
    for key, value in status.details.items():
        print(f"  {key}: {value}")
    role_note = privileged_role_warning(status.details.get("role"))
    if role_note:
        print("  WARNING:", role_note)
    if not args.metadata:
        return 0

    database = args.database or settings.snowflake.database or status.details.get("database", "")
    if not database or database == "-":
        print("\nNo database to inspect: pass --database or set SNOWFLAKE_DATABASE.")
        return 2
    print(f"\nMetadata for database {database} (from INFORMATION_SCHEMA; nothing is inferred):")
    meta = MetadataService(service)
    snap = meta.snapshot(database)
    audit.record("scripts", "metadata_load", STATUS_FAILURE if snap.errors else STATUS_SUCCESS,
                 snap.duration_ms, snap.errors[0][1] if snap.errors else "none")

    print(f"  queries run: {snap.queries_run}, {snap.duration_ms:.0f} ms")
    print(f"  databases visible: {len(snap.databases)}   schemas: {snap.schemas}")
    for t in snap.tables:
        cols = len(snap.columns_of(t.schema, t.name))
        rc = "n/a" if t.row_count is None else t.row_count
        print(f"  {t.schema}.{t.name:<26} {t.table_type:<10} rows(metadata)={rc!s:<8} columns={cols}")
    if snap.tables:
        print("  exact COUNT(*) (where permitted):")
        for rc in meta.exact_row_counts(database, [t for t in snap.tables if t.table_type != "VIEW"]):
            print(f"    {rc.schema}.{rc.table}: " +
                  (str(rc.value) if rc.value is not None else f"NOT AVAILABLE ({rc.error_category}): {rc.error_message}"))
    print(f"  lineage edges found: {len(snap.lineage)}   defects registered: {len(snap.defects)}")
    for note in snap.notes:
        print("  note:", note)
    if snap.errors:
        print("\nPARTIAL FAILURES (exact Snowflake messages):")
        for section, category, message in snap.errors:
            print(f"  [{section}] ({category}) {message}")
        if any(c == "permission" for _, c, _ in snap.errors):
            print(PERMISSION_HELP)
        if any(c == "not_found" for _, c, _ in snap.errors):
            print("NOT FOUND means missing OR not visible to the role (Snowflake uses one message). "
                  "If you expect the sample dataset, run: python scripts/setup_snowflake.py --execute")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
