"""Test fixtures: table structures that mirror the synthetic sample dataset DDL (sql/01_database_setup.sql)."""
import dataclasses
import re

from copilot.services.metadata_service import ColumnInfo, TableStructure

DB = "COPILOT_SAMPLE_DB"


def _col(schema, table, pos, name, display, nullable, default=""):
    m = re.match(r"^([A-Z_]+)(?:\((\d+)(?:,(\d+))?\))?$", display)
    fam, a, b = m.group(1), m.group(2), m.group(3)
    if fam == "VARCHAR":
        return ColumnInfo(schema, table, name, pos, "TEXT", nullable, int(a), None, None, default, "")
    if fam == "NUMBER":
        return ColumnInfo(schema, table, name, pos, "NUMBER", nullable, None, int(a or 38), int(b or 0), default, "")
    return ColumnInfo(schema, table, name, pos, fam, nullable, None, None, None, default, "")


def make(schema, table, cols, pk=(), rows=None, table_type="BASE TABLE", database=DB, identity=()):
    columns = tuple(_col(schema, table, i, c[0], c[1], c[2], c[3] if len(c) > 3 else "")
                    for i, c in enumerate(cols, 1))
    columns = tuple(dataclasses.replace(c, is_identity=True) if c.name in identity else c for c in columns)
    return TableStructure(database, schema, table, table_type, rows, columns, tuple(pk), (), "2026-01-01T00:00:00+00:00")


def customer():
    return make("RAW", "CUSTOMER", [
        ("CUSTOMER_ID", "NUMBER(10,0)", False), ("CUSTOMER_REF", "VARCHAR(20)", True),
        ("FULL_NAME", "VARCHAR(100)", True), ("EMAIL", "VARCHAR(150)", True), ("COUNTRY_CODE", "VARCHAR(2)", True),
        ("REGION", "VARCHAR(20)", True), ("CUSTOMER_SEGMENT", "VARCHAR(15)", True), ("REGISTERED_DATE", "DATE", True),
        ("VIN", "VARCHAR(17)", True), ("PRODUCT_ID", "NUMBER(10,0)", True), ("IS_ACTIVE", "BOOLEAN", True),
        ("LOAD_TS", "TIMESTAMP_NTZ", True)], pk=("CUSTOMER_ID",), rows=2010)


def alert():
    return make("RAW", "CUSTOMER_ALERT", [
        ("ALERT_ID", "NUMBER(12,0)", False), ("CUSTOMER_ID", "NUMBER(10,0)", True), ("ALERT_TS", "TIMESTAMP_NTZ", True),
        ("ALERT_TYPE", "VARCHAR(20)", True), ("ALERT_CODE", "VARCHAR(12)", True), ("SEVERITY", "VARCHAR(10)", True),
        ("ALERT_DESCRIPTION", "VARCHAR(200)", True), ("ODOMETER_KM", "NUMBER(9,0)", True), ("STATUS", "VARCHAR(15)", True),
        ("RESOLVED_TS", "TIMESTAMP_NTZ", True), ("SOURCE_SYSTEM", "VARCHAR(15)", True), ("LOAD_TS", "TIMESTAMP_NTZ", True)],
        pk=("ALERT_ID",), rows=15000)


def product():
    return make("RAW", "PRODUCT", [
        ("PRODUCT_ID", "NUMBER(10,0)", False), ("MODEL_CODE", "VARCHAR(20)", False), ("MODEL_NAME", "VARCHAR(60)", True),
        ("MODEL_YEAR", "NUMBER(4,0)", True), ("POWERTRAIN", "VARCHAR(10)", True), ("PLATFORM", "VARCHAR(30)", True),
        ("LAUNCH_DATE", "DATE", True), ("IS_ACTIVE", "BOOLEAN", True), ("LOAD_TS", "TIMESTAMP_NTZ", True)],
        pk=("PRODUCT_ID",), rows=24)


def fact():
    return make("ANALYTICS", "FACT_CUSTOMER_ALERT", [
        ("ALERT_KEY", "NUMBER(38,0)", False), ("ALERT_ID", "NUMBER(12,0)", True), ("CUSTOMER_ID", "NUMBER(10,0)", True),
        ("PRODUCT_ID", "NUMBER(10,0)", True), ("ALERT_TS", "TIMESTAMP_NTZ", True), ("ALERT_DATE", "DATE", True),
        ("ALERT_TYPE", "VARCHAR(20)", True), ("SEVERITY", "VARCHAR(10)", True), ("SEVERITY_RANK", "NUMBER(1,0)", True),
        ("ODOMETER_KM", "NUMBER(9,0)", True), ("STATUS", "VARCHAR(15)", True), ("IS_RESOLVED", "BOOLEAN", True),
        ("RESOLUTION_HOURS", "NUMBER(12,2)", True), ("COUNTRY_CODE", "VARCHAR(2)", True), ("REGION", "VARCHAR(20)", True),
        ("CUSTOMER_SEGMENT", "VARCHAR(15)", True), ("MODEL_CODE", "VARCHAR(20)", True), ("POWERTRAIN", "VARCHAR(10)", True),
        ("SOURCE_SYSTEM", "VARCHAR(15)", True), ("LOAD_TS", "TIMESTAMP_NTZ", True)], pk=("ALERT_KEY",), rows=15062,
                identity=("ALERT_KEY",))


def all_structures():
    return [customer(), alert(), product(), fact()]
