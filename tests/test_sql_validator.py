import pytest

from copilot.services.sql_validator import (
    CAT_DDL, CAT_DML, CAT_OTHER, CAT_SELECT, SqlValidationError, SqlValidator, validate_sql,
)


@pytest.mark.parametrize("sql", [
    "select 1",
    "SELECT * FROM db.sch.t WHERE a = 1;",
    "-- comment\nselect 1",
    "with a as (select 1 x) select * from a",
    "select 1 union all select 2",
    "(select 1)",
    "select 'a;b' as s",
    "select a, count(*) from t group by a qualify row_number() over (order by a) = 1",
])
def test_valid_single_select_is_executable(sql):
    r = validate_sql(sql)
    assert r.is_valid_syntax and r.is_executable
    assert r.statement_count == 1
    assert r.category == CAT_SELECT
    assert r.errors == ()


@pytest.mark.parametrize("sql", [
    "SELEC * FROM t",
    "select * from",
    "select * from t where a = (",
])
def test_invalid_syntax_rejected_with_clear_error(sql):
    r = validate_sql(sql)
    assert not r.is_valid_syntax
    assert not r.is_executable
    assert any("Syntax error" in e for e in r.errors)


@pytest.mark.parametrize("sql", ["", "   ", "\n\t", None, "-- only a comment"])
def test_empty_or_comment_only_rejected(sql):
    r = validate_sql(sql)
    assert not r.is_executable
    assert r.errors


@pytest.mark.parametrize("sql", [
    "create table t (a int)",
    "create or replace table t as select 1",
    "drop table t",
    "alter table t add column b int",
    "truncate table t",
])
def test_ddl_rejected(sql):
    r = validate_sql(sql)
    assert r.is_valid_syntax
    assert not r.is_executable
    assert r.category == CAT_DDL
    assert any("DDL" in e for e in r.errors)


@pytest.mark.parametrize("sql", [
    "insert into t values (1)",
    "update t set a = 1",
    "delete from t",
    "merge into t using s on t.a = s.a when matched then delete",
])
def test_dml_rejected(sql):
    r = validate_sql(sql)
    assert r.is_valid_syntax
    assert not r.is_executable
    assert r.category == CAT_DML
    assert any("DML" in e for e in r.errors)


@pytest.mark.parametrize("sql", [
    "call my_proc()",
    "show tables",
    "describe table t",
    "grant select on t to role r",
    "copy into t from @s",
    "use database x",
    "set x = 1",
    "begin",
])
def test_non_select_statements_rejected(sql):
    r = validate_sql(sql)
    assert not r.is_executable
    assert r.category == CAT_OTHER
    assert any("Only SELECT" in e for e in r.errors)


def test_multiple_statements_rejected():
    r = validate_sql("select 1; select 2")
    assert r.is_valid_syntax
    assert r.statement_count == 2
    assert not r.is_executable
    assert any("Multiple statements" in e for e in r.errors)


def test_select_followed_by_drop_rejected_and_reports_both():
    r = validate_sql("select * from t; drop table t")
    assert not r.is_executable
    assert r.statement_count == 2
    assert any("Multiple statements" in e for e in r.errors)
    assert any("DDL" in e for e in r.errors)


def test_trailing_semicolon_is_single_statement():
    r = validate_sql("select 1;")
    assert r.statement_count == 1 and r.is_executable


def test_semicolon_inside_string_not_split():
    r = validate_sql("select 'x; drop table t' as s")
    assert r.is_executable and r.statement_count == 1


def test_message_property():
    assert "eligible" in validate_sql("select 1").message.lower()
    assert "empty" in validate_sql("").message.lower()


def test_ensure_executable_raises_with_result():
    v = SqlValidator()
    assert v.ensure_executable("select 1").is_executable
    with pytest.raises(SqlValidationError) as ei:
        v.ensure_executable("delete from t")
    assert ei.value.result.category == CAT_DML


# ---- a comment after a semicolon is not a second statement (found via the SQL review sample file)
@pytest.mark.parametrize("sql", [
    "SELECT 1; -- end",
    "-- head\nSELECT 1;\n-- tail\n",
    "SELECT 1;\n/* block */",
    "SELECT 1 -- inline",
    "/* lead */ SELECT 1; /* trail */ -- more",
    "SELECT 1; ;  ",
])
def test_trailing_comments_and_semicolons_do_not_count_as_statements(sql):
    r = validate_sql(sql)
    assert r.statement_count == 1 and r.is_executable and r.errors == ()


def test_comments_between_statements_do_not_inflate_the_count():
    assert validate_sql("SELECT 1; -- c\nSELECT 2").statement_count == 2
    r = validate_sql("SELECT 1; -- c\nDROP TABLE t")
    assert r.statement_count == 2 and not r.is_executable


def test_comment_only_input_is_still_rejected():
    for sql in ("-- only a comment", "/* nothing */", "-- a\n-- b\n;"):
        r = validate_sql(sql)
        assert not r.is_executable and r.errors
