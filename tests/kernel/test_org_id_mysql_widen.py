"""MySQL 升级库 org_id 1366 回归（需 GRAPE_GATE_TEST=1 且可连 MySQL 才跑）。

线上形态复现：存量库（老 DDL，org_id INT）升级到新代码后，新建 runtime 凭据
把「未归属/个人组织」写成 '' 哨兵 → (1366, "Incorrect integer value: ''''")

本用例在同一台 MySQL 上用独立 scratch 库还原这条链：
  1. 建老形态表（org_id INT）并塞存量行；
  2. 直接写 '' → 断言 1366（证明用例确实咬合缺陷）；
  3. 执行声明式迁移（db_setup._uuid_pk_org_domain_migration().run(conn)）
     → 列变字符串族、存量值 '1'/'2' 保留、哨兵 0 → ''；
  4. 同一条 '' 写入成功；重复调用零改动（幂等）。

本机演练（conftest 会清空 DEVOPS_DB_* 防误连生产库，故本用例用独立变量名）：
    GRAPE_GATE_TEST=1 GRAPE_MYSQL_HOST=<host> GRAPE_MYSQL_USER=root \
    GRAPE_MYSQL_PASSWORD=<pw> python -m pytest tests/kernel/test_org_id_mysql_widen.py -q
"""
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
    """独立 scratch 库（用完即拆）。"""
    import pymysql  # noqa: F401  (保留显式依赖声明)

    name = (os.environ.get("GRAPE_GATE_TEST_DB", "grape_gate_test") + "_orgtext")
    root = _connect()
    with root.cursor() as c:
        c.execute(f"DROP DATABASE IF EXISTS {name}")
        c.execute(f"CREATE DATABASE {name}")
    root.close()
    conn = _connect(name)
    # 生产 RDS 默认 STRICT_TRANS_TABLES；本地演练库可能为空 sql_mode（非严格，
    # '' 写 INT 只会告警并截成 0），这里显式对齐生产语义，否则 1366 用例恒过。
    with conn.cursor() as c:
        c.execute("SET SESSION sql_mode='STRICT_TRANS_TABLES,NO_ENGINE_SUBSTITUTION'")
        c.execute(
            "CREATE TABLE organization (id INT NOT NULL AUTO_INCREMENT PRIMARY KEY, "
            "name VARCHAR(128) NOT NULL, slug VARCHAR(64) NOT NULL UNIQUE, "
            "owner_id INT NOT NULL) ENGINE=InnoDB")
        c.execute("INSERT INTO organization (name, slug, owner_id) VALUES ('a','a',1),('b','b',2)")
        c.execute(
            "CREATE TABLE org_member (id INT NOT NULL AUTO_INCREMENT PRIMARY KEY, "
            "org_id INT NOT NULL, user_id INT NOT NULL, invited_by INT DEFAULT 0, "
            "UNIQUE KEY uq_member (org_id, user_id)) ENGINE=InnoDB")
        c.execute("INSERT INTO org_member (org_id, user_id, invited_by) VALUES (1,7,0),(2,8,1)")
        c.execute(
            "CREATE TABLE runtime_credentials (id INT NOT NULL AUTO_INCREMENT PRIMARY KEY, "
            "token_hash VARCHAR(191) NOT NULL, name VARCHAR(191) NOT NULL, "
            "owner_name TEXT, org_id INT DEFAULT 0) ENGINE=InnoDB")
        c.execute("INSERT INTO runtime_credentials (token_hash, name, owner_name, org_id) "
                  "VALUES ('h1','c1','u1',0)")
    try:
        yield conn
    finally:
        conn.close()
        root = _connect()
        with root.cursor() as c:
            c.execute(f"DROP DATABASE IF EXISTS {name}")
        root.close()


def _col_types(conn, table):
    with conn.cursor() as c:
        c.execute(
            "SELECT COLUMN_NAME, DATA_TYPE FROM information_schema.columns "
            "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s", (table,))
        return dict(c.fetchall())


def _run(conn):
    """声明式迁移入口（与注册迁移 202611190100 同一对象、同一执行路径）。"""
    from src.api.db_setup import _uuid_pk_org_domain_migration
    _uuid_pk_org_domain_migration().run(conn)


def test_empty_sentinel_into_int_org_id_raises_1366(scratch_db):
    """缺陷咬合证明：字符串不能写进 INT org_id 列（线上报错原文）。"""
    import pymysql
    with scratch_db.cursor() as c:
        with pytest.raises(pymysql.err.DataError) as ei:
            c.execute("INSERT INTO runtime_credentials (token_hash, name, owner_name, org_id) "
                      "VALUES ('h2','c2','u2','')")
    assert ei.value.args[0] == 1366, ei.value


def test_org_domain_migration_converts_and_is_idempotent(scratch_db, monkeypatch):
    # 本用例用裸 pymysql 连接，后端判定要显式指到 MySQL 分支（conftest 强制 sqlite）
    monkeypatch.setattr("src.kernel.mysql_compat.get_db_backend", lambda: "mysql")
    _run(scratch_db)

    # 本 fixture 建了 organization(id, owner_id) + org_member(org_id, invited_by)
    # + runtime_credentials(org_id) 全部列应转字符串族
    for table, col in (("organization", "id"), ("organization", "owner_id"),
                       ("org_member", "org_id"), ("org_member", "invited_by"),
                       ("runtime_credentials", "org_id")):
        assert _col_types(scratch_db, table)[col] in (
            "text", "mediumtext", "longtext", "varchar"), (table, col)

    with scratch_db.cursor() as c:
        c.execute("SELECT id, owner_id FROM organization ORDER BY id")
        assert c.fetchall() == (("1", "1"), ("2", "2"))     # 存量值保值字符串化
        c.execute("SELECT org_id, invited_by FROM org_member ORDER BY id")
        # invited_by 与 SQLite 分支同口径（_ORG_TEXT_COLS 哨兵改写）：0 → ''
        assert c.fetchall() == (("1", ""), ("2", "1"))
        c.execute("SELECT org_id FROM runtime_credentials")
        assert c.fetchall() == (("",),)                      # 哨兵 0 → ''

    # 同一条 '' 写入现在成功（前端「创建」走的正是这条路）
    with scratch_db.cursor() as c:
        c.execute("INSERT INTO runtime_credentials (token_hash, name, owner_name, org_id) "
                  "VALUES ('h3','c3','u3','')")

    # 幂等：第二遍零改动（列型与数据都不再变化，且不再下发任何 ALTER）
    from src.api.uuid_pk_migration import UuidPkMigration
    traced = []
    real = UuidPkMigration._dangerous_ddl

    def spy(self, c_, ddl):
        traced.append(ddl)
        return real(self, c_, ddl)

    monkeypatch.setattr(UuidPkMigration, "_dangerous_ddl", spy)
    _run(scratch_db)
    assert not [d for d in traced if d.upper().startswith(("ALTER", "DROP"))], traced
    assert _col_types(scratch_db, "runtime_credentials")["org_id"] in (
        "text", "mediumtext", "longtext", "varchar")
    with scratch_db.cursor() as c:
        c.execute("SELECT org_id FROM runtime_credentials ORDER BY id")
        assert c.fetchall() == (("",), ("",))


def test_cross_domain_view_is_skipped_not_written(scratch_db, monkeypatch):
    """非 owner 库里同名的 org 表是跨域可更新视图 → 不 ALTER、不穿透过界写。

    架构守护 A11/B-1 的咬合证明：视图列型是建视图时的快照，ALTER 必 1346/1347，
    UPDATE 会改写 owner 基表。这里用同库视图模拟「本库非 owner」形态（代码只判
    TABLE_TYPE，不依赖跨 schema）。
    """
    from src.api.db_setup import _org_columns_not_text

    # 本用例用裸 pymysql 连接，后端判定要显式指到 MySQL 分支（conftest 强制 sqlite）
    monkeypatch.setattr("src.kernel.mysql_compat.get_db_backend", lambda: "mysql")

    with scratch_db.cursor() as c:
        # owner 侧基表（列仍是 int，模拟别域尚未转换）
        c.execute("CREATE TABLE base_events (id INT PRIMARY KEY, org_id INT)")
        c.execute("INSERT INTO base_events (id, org_id) VALUES (1, 0)")
        c.execute("CREATE VIEW events AS SELECT id, org_id FROM base_events")

    _run(scratch_db)
    # fixture 的 5 列基表照转；events 是视图 → 不 ALTER、不 UPDATE
    with scratch_db.cursor() as c:
        c.execute("SELECT org_id FROM base_events")
        assert c.fetchall() == ((0,),)          # 没有穿透改写 owner 基表
    assert "org_id" in _col_types(scratch_db, "events")   # 视图仍在、未被 ALTER
    assert _col_types(scratch_db, "organization")["id"] in (
        "text", "mediumtext", "longtext", "varchar")

    # 视图列快照不得把「转换未完成」判出来（否则非 owner 域永不盖章）
    assert not [b for b in _org_columns_not_text(scratch_db) if b[0] == "events"]

def test_mysql_varchar_shorter_than_36_is_widened(scratch_db, monkeypatch):
    """存量字符串族但长度 <36 的主键/唯一键成员必须加宽，防 UUID 静默截断。"""
    monkeypatch.setattr("src.kernel.mysql_compat.get_db_backend", lambda: "mysql")
    with scratch_db.cursor() as c:
        c.execute("ALTER TABLE organization MODIFY id VARCHAR(10) NOT NULL")
        c.execute("ALTER TABLE org_member MODIFY org_id VARCHAR(10) NOT NULL")
    _run(scratch_db)
    with scratch_db.cursor() as c:
        c.execute(
            "SELECT TABLE_NAME, COLUMN_NAME, CHARACTER_MAXIMUM_LENGTH "
            "FROM information_schema.columns WHERE TABLE_SCHEMA=DATABASE() "
            "AND ((TABLE_NAME='organization' AND COLUMN_NAME='id') "
            "  OR (TABLE_NAME='org_member' AND COLUMN_NAME='org_id'))")
        lengths = {(r[0], r[1]): r[2] for r in c.fetchall()}
        assert lengths[("organization", "id")] >= 36, lengths
        assert lengths[("org_member", "org_id")] >= 36, lengths
        c.execute("SELECT id FROM organization ORDER BY id")
        assert c.fetchall() == (("1",), ("2",))
