"""Issue #5444 MySQL 真库门禁：部分唯一索引 → 生成列唯一索引。

需 `GRAPE_GATE_TEST=1` 且可连 MySQL 才跑（CI 默认无 MySQL）。
本机演练：
    GRAPE_GATE_TEST=1 GRAPE_MYSQL_HOST=<host> GRAPE_MYSQL_USER=root \\
    GRAPE_MYSQL_PASSWORD=<pw> python -m pytest \\
      tests/api/test_issue_5444_chat_conv_partial_unique_mysql_gate.py -q
"""
from __future__ import annotations

import importlib.util
import os

import pytest

_GRAPE_GATE_TEST = os.environ.get("GRAPE_GATE_TEST", "") == "1"

pytestmark = pytest.mark.skipif(
    not _GRAPE_GATE_TEST,
    reason="MySQL 演练用例：需 GRAPE_GATE_TEST=1（CI 默认无 MySQL）")

_MIG = os.path.join(os.path.dirname(__file__), "..", "..", "scripts",
                    "migrations", "010_chat_conv_partial_unique_mysql.py")


def _load_mig():
    spec = importlib.util.spec_from_file_location("mig_010_gate", _MIG)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _connect(db=None):
    import pymysql

    return pymysql.connect(
        host=os.environ.get("GRAPE_MYSQL_HOST", "127.0.0.1"),
        port=int(os.environ.get("GRAPE_MYSQL_PORT", "3306")),
        user=os.environ.get("GRAPE_MYSQL_USER", "root"),
        password=os.environ.get("GRAPE_MYSQL_PASSWORD", "") or None,
        database=db, charset="utf8mb4", autocommit=True)


def _compat(conn):
    from src.kernel.mysql_compat import MySQLCompatDB

    with conn.cursor() as c:
        c.execute("SELECT DATABASE()")
        name = c.fetchone()[0]
    return MySQLCompatDB(
        host=os.environ.get("GRAPE_MYSQL_HOST", "127.0.0.1"),
        port=int(os.environ.get("GRAPE_MYSQL_PORT", "3306")),
        user=os.environ.get("GRAPE_MYSQL_USER", "root"),
        password=os.environ.get("GRAPE_MYSQL_PASSWORD", ""),
        database=name)


@pytest.fixture()
def scratch_db(monkeypatch):
    name = os.environ.get("GRAPE_GATE_TEST_DB", "grape_gate_test") + "_i5444"
    root = _connect()
    with root.cursor() as c:
        c.execute(f"DROP DATABASE IF EXISTS {name}")
        c.execute(f"CREATE DATABASE {name}")
    root.close()

    conn = _connect(name)
    with conn.cursor() as c:
        c.execute(
            "CREATE TABLE chat_conversations ("
            " id VARCHAR(64) PRIMARY KEY,"
            " agent_session_id VARCHAR(255),"
            " user_id VARCHAR(191) NOT NULL,"
            " backend_session_id VARCHAR(255),"
            " user_gitcode_token TEXT,"
            " repo_key VARCHAR(191) DEFAULT '',"
            " im_channel_id VARCHAR(191) DEFAULT '',"
            " title VARCHAR(255) DEFAULT '',"
            " status VARCHAR(32) DEFAULT 'active',"
            " created_at DATETIME DEFAULT CURRENT_TIMESTAMP,"
            " updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,"
            " conv_type VARCHAR(32) DEFAULT 'general',"
            " issue_number BIGINT DEFAULT 0"
            ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4")
        # 旧形态：WHERE 被丢弃后的全列唯一索引
        c.execute("CREATE UNIQUE INDEX idx_chat_conv_repo_issue "
                  "ON chat_conversations (user_id, repo_key, issue_number, conv_type)")
    mig = _load_mig()
    monkeypatch.setattr(mig, "_is_mysql", lambda _conn: True)
    yield conn, mig
    conn.close()
    root = _connect()
    with root.cursor() as c:
        c.execute(f"DROP DATABASE IF EXISTS {name}")
    root.close()


def _insert_task(conn, cid, user="u1", repo="r1", issue=1):
    with conn.cursor() as c:
        c.execute(
            "INSERT INTO chat_conversations "
            "(id,user_id,repo_key,conv_type,issue_number,title) VALUES (%s,%s,%s,'task',%s,'t')",
            (cid, user, repo, issue))


def test_migration_restores_partial_semantics_on_mysql(scratch_db):
    conn, mig = scratch_db
    compat = _compat(conn)
    report = mig.apply(compat)
    assert report["changed"] is True

    # general 会话可多行（旧全列唯一索引下第二行会 1062）
    with conn.cursor() as c:
        c.execute("INSERT INTO chat_conversations (id,user_id,repo_key,title) "
                  "VALUES ('g1','u1','r1','a')")
        c.execute("INSERT INTO chat_conversations (id,user_id,repo_key,title) "
                  "VALUES ('g2','u1','r1','b')")

    _insert_task(conn, "t1")
    with pytest.raises(Exception) as ei:
        _insert_task(conn, "t2")
    assert "1062" in str(ei.value) or "Duplicate" in str(ei.value)

    # 幂等：再跑一次零变更
    again = mig.apply(compat)
    assert again["changed"] is False
    assert mig.inspect(compat)["applied"] is True

    # 回滚前置：现有两条 general → 必须拒绝
    with pytest.raises(RuntimeError, match="回滚前置条件不满足"):
        mig.rollback(compat)