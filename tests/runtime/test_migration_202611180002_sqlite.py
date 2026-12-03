"""迁移 202611180002 判列的 SQLite 方言分支回归测试（2026-12-03 部署事故）。

背景：`_column_exists` 此前只有 information_schema（MySQL）分支；单库 SQLite
拓扑下 `%s` 占位符直接 `near "%": syntax error`，且 information_schema 本身
不存在——启动期每轮刷「202611180002 补列 runtime_type 失败」。

本文件守住：SQLite 连接上判列走 pragma_table_info，迁移可幂等补列。
"""
import sqlite3

import pytest

from src.domains.runtime.migrations.ensure_runtime_type_info_columns import (
    _column_exists, ensure_runtime_columns,
)


@pytest.fixture()
def sqconn(tmp_path):
    conn = sqlite3.connect(tmp_path / "mig.db")
    conn.execute("CREATE TABLE agent_runtimes (id INTEGER PRIMARY KEY, name TEXT)")
    yield conn
    conn.close()


class TestSqliteDialect:
    def test_column_exists_pragma(self, sqconn):
        c = sqconn.cursor()
        assert _column_exists(c, "agent_runtimes", "name") is True
        assert _column_exists(c, "agent_runtimes", "runtime_type") is False

    def test_ensure_columns_idempotent(self, sqconn, monkeypatch):
        import src.kernel.session_manager as sm
        monkeypatch.setattr(sm, "db", sqconn)
        ensure_runtime_columns()  # 第一次：补两列
        c = sqconn.cursor()
        assert _column_exists(c, "agent_runtimes", "runtime_type") is True
        assert _column_exists(c, "agent_runtimes", "runtime_info") is True
        before = c.execute("SELECT COUNT(*) FROM agent_runtimes").fetchone()[0]
        ensure_runtime_columns()  # 第二次：幂等，不报错不重复加列
        cols = [r[1] for r in c.execute("PRAGMA table_info(agent_runtimes)").fetchall()]
        assert cols.count("runtime_type") == 1
        assert c.execute("SELECT COUNT(*) FROM agent_runtimes").fetchone()[0] == before
