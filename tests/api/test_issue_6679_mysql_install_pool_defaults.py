"""Issue #6679 的 MySQL 真库门禁用例（需 GRAPE_GATE_TEST=1 且可连 MySQL 才跑）。

根因：`mysql_compat._translate_create_table` 剥除了 TEXT 字面量 DEFAULT 却保留
NOT NULL，MySQL 严格模式下省略该列的 INSERT 报 1364 → 安装机池添加安装机 500。
本用例在 MySQL 上建真实 schema，验证两条链路：

1. fresh：翻译后两表 8 列带默认值，省略列的 INSERT（SQLite 时代写法）与显式补列的
   INSERT 都能落库；
2. 存量库（202612070004 时代旧翻译建的表，默认值已被剥除）：启动自检能报出漂移，
   `restore_missing_text_defaults` 回填后省略列的 INSERT 不再 1364，重复运行幂等。

本机演练（conftest 会清空 DEVOPS_DB_* 防误连生产库，故用独立变量名）：
    GRAPE_GATE_TEST=1 GRAPE_MYSQL_HOST=<host> GRAPE_MYSQL_PORT=3306 GRAPE_MYSQL_USER=root \
    GRAPE_MYSQL_PASSWORD=<pw> python -m pytest tests/api/test_issue_6679_mysql_install_pool_defaults.py -q
"""
from __future__ import annotations

import os

import pytest

_GRAPE_GATE_TEST = os.environ.get("GRAPE_GATE_TEST", "") == "1"

pytestmark = pytest.mark.skipif(
    not _GRAPE_GATE_TEST,
    reason="MySQL 演练用例：需 GRAPE_GATE_TEST=1（CI 默认无 MySQL）")


def _connect(db=None):
    import pymysql

    return pymysql.connect(
        host=os.environ.get("GRAPE_MYSQL_HOST", "127.0.0.1"),
        port=int(os.environ.get("GRAPE_MYSQL_PORT", "3306")),
        user=os.environ.get("GRAPE_MYSQL_USER", "root"),
        password=os.environ.get("GRAPE_MYSQL_PASSWORD", "") or None,
        database=db, charset="utf8mb4", autocommit=True)


@pytest.fixture()
def scratch_db():
    name = os.environ.get("GRAPE_GATE_TEST_DB", "grape_gate_test") + "_i6679"
    root = _connect()
    with root.cursor() as c:
        c.execute(f"DROP DATABASE IF EXISTS {name}")
        c.execute(f"CREATE DATABASE {name}")
    root.close()

    from src.domains.mgmt.schema_ddl import _INSTALL_HOSTS_DDL, _INSTALL_RECORDS_DDL
    from src.kernel import mysql_compat as mc

    conn = _connect(name)
    # 连接层建表前先登记服务端版本：默认值形态由它决定（MariaDB 走字面量、老版本剥除）
    mc.set_server_version(conn.get_server_info())
    with conn.cursor() as c:
        c.execute("SET SESSION sql_mode='STRICT_TRANS_TABLES,NO_ENGINE_SUBSTITUTION'")
        c.execute(mc.translate_sql(_INSTALL_HOSTS_DDL))
        c.execute(mc.translate_sql(_INSTALL_RECORDS_DDL))
    yield conn
    conn.close()


def _column_defaults(conn, table):
    with conn.cursor() as c:
        c.execute(
            "SELECT COLUMN_NAME, COLUMN_DEFAULT, IS_NULLABLE FROM information_schema.columns "
            "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s", (table,))
        return {row[0]: (row[1], row[2]) for row in c.fetchall()}


def test_install_host_text_columns_have_defaults(scratch_db):
    cols = _column_defaults(scratch_db, "grape_t_install_hosts")
    for col in ("platform", "last_install_at", "last_error", "last_server_url"):
        default, nullable = cols[col]
        assert nullable == "NO", (col, cols[col])
        assert default is not None, (col, cols[col])


def test_install_records_text_columns_have_defaults(scratch_db):
    cols = _column_defaults(scratch_db, "grape_t_install_records")
    for col in ("failure_reason", "log_excerpt", "dispatched_at", "finished_at"):
        default, nullable = cols[col]
        assert nullable == "NO", (col, cols[col])
        assert default is not None, (col, cols[col])


def test_host_insert_omitting_defaulted_columns_succeeds(scratch_db):
    """省略列的 INSERT（修复前 install.py 的写法）在严格模式下不再 1364。"""
    with scratch_db.cursor() as c:
        c.execute(
            "INSERT INTO grape_t_install_hosts (id, name, credential_id, max_instances) "
            "VALUES ('h1', 'host-1', 0, 1)")
        c.execute("SELECT platform, last_install_at, last_error, last_server_url "
                  "FROM grape_t_install_hosts WHERE id='h1'")
        assert c.fetchone() == ("devbox", "", "", "")


def test_host_insert_with_explicit_columns_succeeds(scratch_db):
    with scratch_db.cursor() as c:
        c.execute(
            "INSERT INTO grape_t_install_hosts "
            "(id, name, credential_id, max_instances, platform, "
            "last_install_at, last_error, last_server_url) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
            ("h2", "host-2", 0, 1, "devbox", "", "", ""))


def test_record_insert_omitting_defaulted_columns_succeeds(scratch_db):
    with scratch_db.cursor() as c:
        c.execute(
            "INSERT INTO grape_t_install_records "
            "(id, owner_name, host_id, credential_id, token_cipher, device_name, status) "
            "VALUES ('r1','o', 'h1', 0, 'x', 'dev', 'pending')")
        c.execute("SELECT failure_reason, log_excerpt, dispatched_at, finished_at "
                  "FROM grape_t_install_records WHERE id='r1'")
        assert c.fetchone() == ("", "", "", "")


# ---- 存量库（202612070004 时代旧翻译建的表）升级链路 ----


@pytest.fixture()
def legacy_scratch():
    """用 strip 形态建表：模拟 202612070004 在 MySQL 上的建表结果（TEXT 默认值被剥除）。"""
    from src.domains.mgmt.schema_ddl import _INSTALL_HOSTS_DDL, _INSTALL_RECORDS_DDL
    from src.kernel import mysql_compat as mc

    name = os.environ.get("GRAPE_GATE_TEST_DB", "grape_gate_test") + "_i6679_legacy"
    root = _connect()
    with root.cursor() as c:
        c.execute(f"DROP DATABASE IF EXISTS {name}")
        c.execute(f"CREATE DATABASE {name}")
    root.close()

    conn = _connect(name)
    mc.set_server_version(conn.get_server_info())
    saved = mc._TEXT_DEFAULT_MODE
    mc._TEXT_DEFAULT_MODE = mc._TEXT_DEFAULT_STRIP
    try:
        with conn.cursor() as c:
            c.execute("SET SESSION sql_mode='STRICT_TRANS_TABLES,NO_ENGINE_SUBSTITUTION'")
            c.execute(mc.translate_sql(_INSTALL_HOSTS_DDL))
            c.execute(mc.translate_sql(_INSTALL_RECORDS_DDL))
    finally:
        mc._TEXT_DEFAULT_MODE = saved
    yield conn
    conn.close()


def test_legacy_schema_is_reported_by_self_check(legacy_scratch):
    """启动自检：源 DDL 有默认值、库里 NOT NULL 且 COLUMN_DEFAULT 为 NULL → 报出来。"""
    from src.domains.mgmt.schema_ddl import _INSTALL_HOSTS_DDL, _INSTALL_RECORDS_DDL
    from src.kernel.ddl_safety import warn_missing_declared_defaults

    with legacy_scratch.cursor() as c:
        hosts = warn_missing_declared_defaults(c, "grape_t_install_hosts", _INSTALL_HOSTS_DDL,
                                              mysql_backend=True)
        records = warn_missing_declared_defaults(c, "grape_t_install_records", _INSTALL_RECORDS_DDL,
                                                 mysql_backend=True)
    assert {"platform", "last_install_at", "last_error", "last_server_url"} <= set(hosts)
    assert {"failure_reason", "log_excerpt", "dispatched_at", "finished_at"} <= set(records)


def test_legacy_schema_omitting_columns_still_1364(legacy_scratch):
    """缺陷复现：迁移前，省略列的 INSERT 在严格模式报 1364。"""
    import pymysql

    with pytest.raises(pymysql.err.OperationalError) as exc:
        with legacy_scratch.cursor() as c:
            c.execute("INSERT INTO grape_t_install_hosts (id, name, credential_id, max_instances) "
                      "VALUES ('legacy-1','h',0,1)")
    assert exc.value.args[0] == 1364


def test_migration_backfills_legacy_defaults(legacy_scratch):
    """迁移回填后：两表 8 列都有默认值，省列 INSERT 不再 1364，且二次运行为空（幂等）。"""
    from src.domains.mgmt.migrations.install_pool_text_defaults import (
        restore_missing_text_defaults,
    )

    with legacy_scratch.cursor() as c:
        restored = restore_missing_text_defaults(c)
    for col in ("platform", "last_install_at", "last_error", "last_server_url"):
        assert f"grape_t_install_hosts.{col}" in restored, restored
    for col in ("failure_reason", "log_excerpt", "dispatched_at", "finished_at"):
        assert f"grape_t_install_records.{col}" in restored, restored

    hosts = _column_defaults(legacy_scratch, "grape_t_install_hosts")
    for col in ("platform", "last_install_at", "last_error", "last_server_url"):
        assert hosts[col][0] is not None and hosts[col][1] == "NO", hosts[col]

    with legacy_scratch.cursor() as c:
        assert restore_missing_text_defaults(c) == []

    with legacy_scratch.cursor() as c:
        c.execute("INSERT INTO grape_t_install_hosts (id, name, credential_id, max_instances) "
                  "VALUES ('legacy-2','h',0,1)")
        c.execute("SELECT platform, last_install_at, last_error, last_server_url "
                  "FROM grape_t_install_hosts WHERE id='legacy-2'")
        assert c.fetchone() == ("devbox", "", "", "")