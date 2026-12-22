"""Issue #7677：claim 锁内 SQL 条数与候选数解耦。

在 db_lock 持有期内统计 ``_rt_db`` 游标 execute 次数。候选批量化后，1/5/20 个
候选的单次 claim 应执行相同数量的锁内 SQL：候选复核是一条 ``WHERE id IN (...)``
批量读 + 一条活跃会话快照，原子 UPDATE 只作用于首个通过候选。
"""
import pytest

from src.domains.runtime.engine import service as svc
from src.kernel.session_manager import db, db_lock

_REPO = "sqlbudget/repo"
_RUNTIME = 1
_SEQ_BASE = 900000


class _CountingLock:
    def __init__(self, real):
        self._real = real
        self.depth = 0
        self.count = 0

    def __enter__(self):
        self._real.acquire()
        self.depth += 1
        return self

    def __exit__(self, *exc):
        self.depth -= 1
        self._real.release()
        return False

    def __getattr__(self, item):
        return getattr(self._real, item)


class _CountingCursor:
    def __init__(self, cursor, lock):
        self._cursor = cursor
        self._lock = lock

    def execute(self, *args, **kwargs):
        if self._lock.depth > 0:
            self._lock.count += 1
        return self._cursor.execute(*args, **kwargs)

    def executemany(self, *args, **kwargs):
        if self._lock.depth > 0:
            self._lock.count += 1
        return self._cursor.executemany(*args, **kwargs)

    def __getattr__(self, item):
        return getattr(self._cursor, item)


class _CountingConn:
    def __init__(self, conn, lock):
        self._conn = conn
        self._lock = lock

    def cursor(self, *args, **kwargs):
        return _CountingCursor(self._conn.cursor(*args, **kwargs), self._lock)

    def execute(self, *args, **kwargs):
        if self._lock.depth > 0:
            self._lock.count += 1
        return self._conn.execute(*args, **kwargs)

    def __getattr__(self, item):
        return getattr(self._conn, item)


def _reset_tasks():
    with db_lock:
        db.cursor().execute("DELETE FROM agent_tasks WHERE runtime_id=?", (_RUNTIME,))
        db.commit()


def _enqueue(index: int, *, issue_session: str = ""):
    return svc.enqueue_task(
        agent_session_id=f"budget-sess-{index}",
        runtime_id=_RUNTIME,
        prompt="p",
        event_seq=_SEQ_BASE + index,
        issue_id=f"#budget-{index}",
        repo_key=_REPO,
        agent_type="coding",
        skill="coding",
        issue_session_id=issue_session or f"budget-issue-{index}",
    )


def test_claim_lock_sql_count_is_flat(monkeypatch):
    lock = _CountingLock(db_lock)
    monkeypatch.setattr(svc, "db_lock", lock)
    monkeypatch.setattr(svc, "_rt_db", _CountingConn(svc._rt_db, lock))
    monkeypatch.setattr(svc, "_recover_stale_dispatched", lambda: None)
    counts = {}
    for size in (1, 5, 20):
        _reset_tasks()
        for i in range(size):
            _enqueue(size * 100 + i)
        lock.count = 0
        task = svc.claim(_RUNTIME, deterministic_only=True)
        assert task, f"{size} 个候选应至少认领一个"
        counts[size] = lock.count
    _reset_tasks()
    print(f"claim lock SQL counts by candidate size: {counts}")
    assert len(set(counts.values())) == 1, (
        f"claim 锁内 SQL 条数应不随候选数变化，实测 {counts}")