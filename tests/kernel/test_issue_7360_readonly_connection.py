"""Issue #7360 R4：session_manager 只读连接获取能力。"""

import sqlite3

import pytest

from src.kernel import session_manager as sm


def _seed_db(path):
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE probe (id INTEGER)") 
    conn.execute("INSERT INTO probe VALUES (1)")
    conn.commit()
    conn.close()


def test_readonly_connection_reads_but_rejects_writes(tmp_path, monkeypatch):
    db_path = tmp_path / "readonly.db"
    _seed_db(db_path)
    monkeypatch.setenv("DEVOPS_DB_PATH", str(db_path))
    monkeypatch.setenv("DEVOPS_DB_BACKEND", "sqlite")

    conn = sm.new_readonly_connection()
    try:
        assert conn.execute("SELECT id FROM probe").fetchone() == (1,)
        assert conn.execute("PRAGMA query_only").fetchone()[0] == 1
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("INSERT INTO probe VALUES (2)")
    finally:
        conn.close()