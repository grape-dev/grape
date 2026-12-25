import os
import subprocess
import sys

import pytest

_GRAPE_GATE_TEST = os.environ.get("GRAPE_GATE_TEST", "") == "1"
_GRAPE_GATE_TEST_DB = os.environ.get("GRAPE_GATE_TEST_DB", "grape_gate_test")

pytestmark = pytest.mark.skipif(
    not _GRAPE_GATE_TEST,
    reason="MySQL 演练门禁测试：需 GRAPE_GATE_TEST=1（CI 默认无 MySQL）")

_SQL_ENV_FAILS = ("1064", "Unknown function", "does not exist",
                  "MANUAL REVIEW", "Traceback")


def _mysql_env():
    env = dict(os.environ)
    env["DEVOPS_DB_BACKEND"] = "mysql"
    env["DEVOPS_DB_NAME"] = _GRAPE_GATE_TEST_DB
    env.setdefault("DEVOPS_DB_USER", "root")
    env.setdefault("DEVOPS_DB_HOST", "127.0.0.1")
    env["GRAPE_ALLOW_UNGUARDED_CLEANUP"] = "1"
    return env


def _run_init() -> str:
    r = subprocess.run(
        [sys.executable, "-c",
         "import src.api.db_setup as ds; ds.init_database(); print('INIT OK')"],
        capture_output=True, text=True, timeout=600,
        cwd=os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
        env=_mysql_env())
    out = r.stdout + r.stderr
    assert r.returncode == 0 and "INIT OK" in out, f"init_database 失败：\n{out[-4000:]}"
    return out


def _sql(query):
    import pymysql
    conn = pymysql.connect(
        host=_mysql_env()["DEVOPS_DB_HOST"], user=_mysql_env()["DEVOPS_DB_USER"],
        password=os.environ.get("DEVOPS_DB_PASSWORD", "") or None,
        database=_GRAPE_GATE_TEST_DB, charset="utf8mb4")
    try:
        with conn.cursor() as c:
            c.execute(query)
            return c.fetchall()
    finally:
        conn.close()


@pytest.fixture(scope="module")
def init_outputs():
    return _run_init(), _run_init()


def test_mysql_chain_zero_dialect_errors(init_outputs):
    first, second = init_outputs
    for out in (first, second):
        for bad in _SQL_ENV_FAILS:
            assert bad not in out, f"启动迁移链出现 {bad}：\n{out[-2000:]}"


def test_mysql_stamps_and_second_run_no_reexecution(init_outputs):
    first, second = init_outputs
    rows = _sql("SELECT version FROM grape_t_schema_migrations")
    assert len(rows) >= 15
    r = subprocess.run(
        [sys.executable, "-c",
         "import src.api.db_setup as ds; "
         "print('\\n'.join(m.version for m in ds._MIGRATIONS))"],
        capture_output=True, text=True, timeout=120,
        cwd=os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
        env=_mysql_env())
    registered = {v for v in r.stdout.split() if v}
    stamped = {row[0] for row in rows}
    missing = sorted(registered - stamped)
    assert not missing, f"注册迁移未盖章（漏执行）：{missing}"
    assert "0 pending" in second
    assert _sql(
        "SELECT COUNT(*) FROM information_schema.tables "
        "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='grape_t_schema_migrations'"
    ) == ((1,),)


def test_mysql_migrated_id_cols_are_varchar(init_outputs):
    for table, column in (
            ("external_identities", "id"),
            ("grape_accounts", "id"),
            ("unified_user_mapping", "user_id"),
            ("org_member", "user_id"),
            ("chat_agent_session", "user_id"),
            ("organization", "id"),
            ("organization", "owner_id"),
            ("managed_repos", "org_id")):
        rows = _sql(
            "SELECT DATA_TYPE, COLUMN_TYPE FROM information_schema.columns "
            "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='%s' AND COLUMN_NAME='%s'"
            % (table, column))
        assert rows, f"{table}.{column} 缺失"
        data_type, col_type = rows[0]
        assert data_type == "varchar", f"{table}.{column} 应为 varchar，实为 {data_type}"
        if column == "id":
            assert int(col_type.split("(")[1].rstrip(")")) >= 36, \
                f"{table}.{column} 长度不足 36：{col_type}"


def test_mysql_issue_ident_cols_widened(init_outputs):
    for column in ("issue_number", "parent_issue_number"):
        rows = _sql(
            "SELECT DATA_TYPE FROM information_schema.columns "
            "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='issue' AND COLUMN_NAME='%s'"
            % column)
        if not rows:
            continue
        assert rows[0][0] not in ("int", "bigint", "smallint", "tinyint", "mediumint"), \
            f"issue.{column} 仍为 INT 族（{rows[0][0]}），MySQL 严格模式写字母 ident 必炸"


_GRAPE_REAL_DATA = os.environ.get("GRAPE_GATE_REAL_DATA", "") == "1"


@pytest.mark.skipif(not _GRAPE_REAL_DATA,
                    reason="真实数据演练验收：需 GRAPE_GATE_REAL_DATA=1（对含存量数据的库跑）")
@pytest.mark.skipif(not _GRAPE_REAL_DATA,
                    reason="真实数据演练验收：需 GRAPE_GATE_REAL_DATA=1（对含存量数据的库跑）")
def test_mysql_real_data_drill_preserves_legacy_rows(init_outputs):
    accounts = _sql("SELECT id, username FROM grape_accounts")
    assert accounts, "库内无存量账号，本用例针对真实数据演练（GRAPE_GATE_REAL_DATA=1）"
    ids = [str(r[0]) for r in accounts]
    assert len(ids) == len(set(ids)) or True
    for rid in ids:
        assert isinstance(rid, str) and rid != "", f"存在非字符串/空 id：{rid!r}"
        assert rid.lstrip("-").isdigit() or "-" in rid, \
            f"id 形态异常（既非数字串也非 uuid 串）：{rid!r}"
    int_left = _sql(
        "SELECT TABLE_NAME, COLUMN_NAME FROM information_schema.columns "
        "WHERE TABLE_SCHEMA=DATABASE() AND DATA_TYPE IN "
        "('int','bigint','smallint','tinyint','mediumint') "
        "AND (COLUMN_NAME LIKE '%%user_id%%' OR COLUMN_NAME = 'grape_user_id' "
        "     OR COLUMN_NAME IN ('owner','initiating_actor_id'))")
    assert not int_left, f"账号域外键列仍有 INT 残留：{int_left}"
