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
        ensure_runtime_columns()
        c = sqconn.cursor()
        assert _column_exists(c, "agent_runtimes", "runtime_type") is True
        assert _column_exists(c, "agent_runtimes", "runtime_info") is True
        before = c.execute("SELECT COUNT(*) FROM agent_runtimes").fetchone()[0]
        ensure_runtime_columns()
        cols = [r[1] for r in c.execute("PRAGMA table_info(agent_runtimes)").fetchall()]
        assert cols.count("runtime_type") == 1
        assert c.execute("SELECT COUNT(*) FROM agent_runtimes").fetchone()[0] == before
