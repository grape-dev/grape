"""Issue #8159: worktree archive active-task guard reuses canonical task states.

The archive prune guard must keep issue worktrees whose tasks are still in an
active state, including ``pending_self_report`` (a canonical active status the
local tuple used to miss), and must release ``completed`` ones.
"""
import contextlib
import os
import sqlite3
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from src.domains.runtime.engine import worktree_guard as wg


class _Conn:
    """Adapter so a bare sqlite3 connection matches the bulk reader surface.

    The guard calls ``conn.execute(...)`` and then ``conn.fetchall()`` on the
    same object; sqlite3 keeps the cursor on the connection result instead.
    """

    def __init__(self, conn):
        self._conn = conn
        self._cur = None

    def execute(self, sql, params=()):
        self._cur = self._conn.execute(sql, params)
        return self._cur

    def fetchall(self):
        return self._cur.fetchall() if self._cur is not None else []


def _memory_db():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE agent_tasks (id INTEGER PRIMARY KEY, issue_id TEXT, status TEXT, repo_key TEXT)")
    rows = [
        ("9001", "pending_self_report"),
        ("9002", "completed"),
        ("9003", "running"),
        ("9004", "queued"),
        ("9005", "dispatched"),
        ("9006", "failed"),
    ]
    conn.executemany("INSERT INTO agent_tasks (issue_id, status, repo_key) VALUES (?,?,?)",
                     [(issue, status, "gitcode:grape-dev/grape") for issue, status in rows])
    conn.commit()
    return conn


def test_active_issue_keys_include_pending_self_report(monkeypatch):
    import src.kernel.bulk_read as bulk_read
    conn = _memory_db()
    monkeypatch.setattr(bulk_read, "reader", lambda: contextlib.nullcontext(_Conn(conn)))
    ok, keys = wg._active_issue_keys()
    assert ok is True
    assert "9001" in keys, "pending_self_report tasks must protect their issue worktree"
    assert {"9003", "9004", "9005"} <= keys
    assert "9002" not in keys and "9006" not in keys


def test_active_issue_keys_filters_by_repo_key(monkeypatch):
    import src.kernel.bulk_read as bulk_read
    conn = _memory_db()
    conn.execute("INSERT INTO agent_tasks (issue_id, status, repo_key) VALUES (?,?,?)",
                 ("9100", "pending_self_report", "gitcode:other/repo"))
    conn.commit()
    monkeypatch.setattr(bulk_read, "reader", lambda: contextlib.nullcontext(_Conn(conn)))
    ok, keys = wg._active_issue_keys("gitcode:grape-dev/grape")
    assert ok is True
    assert "9001" in keys
    assert "9100" not in keys
