"""One-time creation of a least-privilege sandbox role (administrative, opt-in, CLI only).

Separate from the sample-data scripts on purpose: those never GRANT anything. This module
generates a small FIXED set of statements, each restricted to one role, one database and one
warehouse, and refuses anything else (see ``check_statements``).
"""
from __future__ import annotations

import re

from copilot.utils.validators import is_valid_identifier, quote_identifier

ADMIN_ROLES = ("ACCOUNTADMIN", "SECURITYADMIN")      # roles able to create roles and transfer ownership
DEFAULT_ROLE = "COPILOT_SANDBOX"
DEFAULT_DATABASE = "COPILOT_SAMPLE_DB"
ROLE_COMMENT = "COPILOT_SYNTHETIC_SAMPLE: least-privilege role for the AI Engineering Copilot sample database"


def build_statements(role: str, database: str, warehouse: str, user: str) -> list:
    """Ordered statements. Ownership moves tables/views first, schemas next, the database last, so
    each step is still permitted for the administrator performing it."""
    for label, value in (("role", role), ("database", database), ("warehouse", warehouse)):
        if not is_valid_identifier(value):
            raise ValueError(f"{label} must be a simple identifier, got {value!r}")
    r, d, w, u = (quote_identifier(role.upper()), quote_identifier(database.upper()),
                  quote_identifier(warehouse.upper()), quote_identifier(user))
    return [
        f"CREATE ROLE IF NOT EXISTS {r} COMMENT = '{ROLE_COMMENT}'",
        f"GRANT ROLE {r} TO USER {u}",
        f"GRANT USAGE ON WAREHOUSE {w} TO ROLE {r}",
        f"GRANT OWNERSHIP ON ALL TABLES IN DATABASE {d} TO ROLE {r} COPY CURRENT GRANTS",
        f"GRANT OWNERSHIP ON ALL VIEWS IN DATABASE {d} TO ROLE {r} COPY CURRENT GRANTS",
        f"GRANT OWNERSHIP ON ALL SCHEMAS IN DATABASE {d} TO ROLE {r} COPY CURRENT GRANTS",
        f"GRANT OWNERSHIP ON DATABASE {d} TO ROLE {r} COPY CURRENT GRANTS",
    ]


def check_statements(statements, role: str, database: str) -> list:
    """Policy check: only the expected shapes, only for ``role`` and ``database``. Returns problems."""
    r, d = quote_identifier(role.upper()), quote_identifier(database.upper())
    allowed = [
        re.compile(rf"^CREATE ROLE IF NOT EXISTS {re.escape(r)} COMMENT = '[^']*'$"),
        re.compile(rf"^GRANT ROLE {re.escape(r)} TO USER \"[^\"]+\"$"),
        re.compile(rf"^GRANT USAGE ON WAREHOUSE \"[A-Z0-9_$]+\" TO ROLE {re.escape(r)}$"),
        re.compile(rf"^GRANT OWNERSHIP ON ALL (TABLES|VIEWS|SCHEMAS) IN DATABASE {re.escape(d)} "
                   rf"TO ROLE {re.escape(r)} COPY CURRENT GRANTS$"),
        re.compile(rf"^GRANT OWNERSHIP ON DATABASE {re.escape(d)} TO ROLE {re.escape(r)} COPY CURRENT GRANTS$"),
    ]
    problems = []
    for s in statements:
        if not any(p.match(s) for p in allowed):
            problems.append(f"statement not in the allowed set: {s[:100]}")
        if re.search(r"(?i)\b(ACCOUNTADMIN|SECURITYADMIN|SYSADMIN|PUBLIC|CORTEX)\b", s):
            problems.append(f"statement mentions a forbidden role/feature: {s[:100]}")
    return problems
