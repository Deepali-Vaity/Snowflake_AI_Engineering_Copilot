import pytest

from copilot.services.role_setup_service import (
    ADMIN_ROLES, DEFAULT_DATABASE, DEFAULT_ROLE, build_statements, check_statements,
)


def stmts(**kw):
    args = dict(role=DEFAULT_ROLE, database=DEFAULT_DATABASE, warehouse="AI_WH", user="SOME_USER")
    args.update(kw)
    return build_statements(**args)


def test_plan_has_expected_shape_and_order():
    s = stmts()
    assert s[0].startswith('CREATE ROLE IF NOT EXISTS "COPILOT_SANDBOX"')
    assert s[1] == 'GRANT ROLE "COPILOT_SANDBOX" TO USER "SOME_USER"'
    assert s[2] == 'GRANT USAGE ON WAREHOUSE "AI_WH" TO ROLE "COPILOT_SANDBOX"'
    # tables/views/schemas first, the database LAST (so the administrator keeps the right to do each step)
    kinds = [x.split(" IN DATABASE")[0].split("ALL ")[-1] if "ALL " in x else "DATABASE" for x in s[3:]]
    assert kinds == ["TABLES", "VIEWS", "SCHEMAS", "DATABASE"]


def test_plan_passes_its_own_policy():
    assert check_statements(stmts(), DEFAULT_ROLE, DEFAULT_DATABASE) == []


def test_least_privilege_nothing_extra_is_granted():
    text = "\n".join(stmts()).upper()
    for banned in ("CREATE DATABASE", "ON ACCOUNT", "MANAGE GRANTS", "TO ROLE ACCOUNTADMIN", "TO ROLE SYSADMIN",
                   "TO ROLE PUBLIC", "WITH GRANT OPTION", "CORTEX", "USE ROLE"):
        assert banned not in text
    # every GRANT targets the sandbox role (or a user, for role membership)
    for line in stmts():
        if line.startswith("GRANT") and " TO USER " not in line:
            assert line.endswith('TO ROLE "COPILOT_SANDBOX"') or line.endswith("COPY CURRENT GRANTS")


@pytest.mark.parametrize("bad", ["x; DROP ROLE y", "my role", "", "a'b", 'a"b'])
@pytest.mark.parametrize("field", ["role", "database", "warehouse"])
def test_unsafe_identifiers_rejected(field, bad):
    with pytest.raises(ValueError):
        stmts(**{field: bad})


def test_policy_rejects_off_plan_statements():
    r, d = DEFAULT_ROLE, DEFAULT_DATABASE
    for bad in ['GRANT OWNERSHIP ON DATABASE "OTHER_DB" TO ROLE "COPILOT_SANDBOX" COPY CURRENT GRANTS',
                'GRANT OWNERSHIP ON DATABASE "COPILOT_SAMPLE_DB" TO ROLE "SYSADMIN" COPY CURRENT GRANTS',
                'GRANT ALL ON DATABASE "COPILOT_SAMPLE_DB" TO ROLE "COPILOT_SANDBOX"',
                'GRANT ROLE "ACCOUNTADMIN" TO USER "U"',
                'GRANT CREATE DATABASE ON ACCOUNT TO ROLE "COPILOT_SANDBOX"',
                'DROP ROLE "COPILOT_SANDBOX"']:
        assert check_statements([bad], r, d), bad


def test_admin_roles_constant():
    assert set(ADMIN_ROLES) == {"ACCOUNTADMIN", "SECURITYADMIN"}


def test_user_name_is_quoted_not_interpolated():
    s = stmts(user='bob"; DROP ROLE x; --')
    assert 'TO USER "bob""; DROP ROLE x; --"' in s[1]
