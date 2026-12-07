"""Issue #5182 B1：迁移 202611260012 建 run_id 反查索引（判存 + post_check 校验索引）。

线上缺陷：迁移用 `CREATE INDEX IF NOT EXISTS`（MySQL 8 报 1064）→ 永不盖章，且
post_check 只校验三列，即使「列在、索引缺」也会盖章，run_id 反查恒全表扫描。
本用例在 sqlite 上验证迁移语义（判存建索引、幂等、post_check 缺索引时不盖章）。
"""
from __future__ import annotations

import sqlite3

import pytest

from src.domains.runtime.migrations import agent_run_columns as mig

INDEXES = {
    "idx_agent_tasks_run_id",
    "idx_takeover_sessions_run_id",
}


@pytest.fixture()
def conn(tmp_path, monkeypatch):
    c = sqlite3.connect(str(tmp_path / "mig5182.db"))
    c.executescript(
        """
        CREATE TABLE agent_tasks (id TEXT PRIMARY KEY, event_seq INTEGER DEFAULT 0);
        CREATE TABLE takeover_sessions (id TEXT PRIMARY KEY);
        """
    )
    c.commit()

    class _Lock:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    # 迁移内部 `from src.kernel.owner_db import db_pair` 在调用时解析；
    # 本用例只验 DDL 语义，连接与锁都指向 fixture。
    from src.kernel import owner_db

    monkeypatch.setattr(owner_db, "db_pair", lambda domain: (c, _Lock()))
    return c


def _index_names(conn, table) -> set:
    return {r[1] for r in conn.execute(f"PRAGMA index_list('{table}')").fetchall()}


def test_indexes_declared_as_name_table_column():
    assert all(isinstance(t, tuple) and len(t) == 3 for t in mig.RUN_ID_INDEXES)


def test_add_creates_columns_and_indexes(conn):
    mig.add_agent_run_columns(conn=conn)
    cols = {r[1] for r in conn.execute("PRAGMA table_info('agent_tasks')").fetchall()}
    assert {"run_id", "generation"} <= cols
    assert "idx_agent_tasks_run_id" in _index_names(conn, "agent_tasks")
    assert "idx_takeover_sessions_run_id" in _index_names(conn, "takeover_sessions")


def test_add_is_idempotent(conn):
    mig.add_agent_run_columns(conn=conn)
    mig.add_agent_run_columns(conn=conn)  # 每次启动重跑，不得重复建/报错
    assert "idx_agent_tasks_run_id" in _index_names(conn, "agent_tasks")
    assert "idx_takeover_sessions_run_id" in _index_names(conn, "takeover_sessions")


def test_post_check_passes_with_indexes(conn):
    mig.add_agent_run_columns(conn=conn)
    mig.verify_agent_run_columns(conn=conn)  # 不抛


def test_post_check_fails_when_index_missing(conn):
    """「列在、索引缺」不得盖章——否则索引永久丢失（本次缺陷后果链）。"""
    mig.add_agent_run_columns(conn=conn)
    conn.execute("DROP INDEX idx_agent_tasks_run_id")
    conn.commit()
    with pytest.raises(RuntimeError) as exc:
        mig.verify_agent_run_columns(conn=conn)
    assert "缺索引" in str(exc.value)
