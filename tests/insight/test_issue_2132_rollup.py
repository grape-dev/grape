import sys
import types
from datetime import datetime, timedelta, timezone

from src.domains.insight.observability import rollup


class _FakeCursor:
    def __init__(self):
        self.sqls = []

    def execute(self, sql, params=()):
        self.sqls.append((sql, params))
        return self

    def fetchall(self):
        return []


class _FakeDB:
    def __init__(self, cursor):
        self._cur = cursor

    def cursor(self):
        return self._cur


class _LockRecorder:

    def __init__(self, cursor):
        self._cur = cursor
        self.locked_sqls = []
        self._depth = 0

    def __enter__(self):
        self._depth += 1
        return self

    def __exit__(self, *a):
        self._depth -= 1
        if self._depth == 0:
            self.locked_sqls = list(self._cur.sqls)
        return False


def _install(monkeypatch, db, lock):
    holder = types.ModuleType("src.kernel.owner_db")
    holder.db_pair = lambda dom: (db, lock)
    monkeypatch.setitem(sys.modules, "src.kernel.owner_db", holder)


def test_runtime_history_pushes_down_cutoff_for_both_formats(monkeypatch):
    cur = _FakeCursor()
    lock = _LockRecorder(cur)
    _install(monkeypatch, _FakeDB(cur), lock)

    rollup.runtime_history([1, 2], range_str="6h")
    sql = lock.locked_sqls[0][0] if lock.locked_sqls else None
    assert sql, "没有 SQL 落到锁内"
    assert "sampled_at >= ? OR sampled_at >= ?" in sql, sql
    assert "WHERE runtime_id IN (?,?)" in sql, sql
    params = lock.locked_sqls[0][1]
    assert len(params) == 4, params
    assert "T" in params[2], "ISO 起点"
    assert " " in params[3] and "T" not in params[3], "裸格式起点"


def test_runtime_history_aggregates_rows(monkeypatch):
    now = datetime.now(timezone.utc)
    sampled = (now - timedelta(minutes=5)).isoformat()
    rows = [(1, sampled, 10.0, 20.0, 30.0, 90)]

    class _Cur(_FakeCursor):
        def fetchall(self):
            return rows

    cur = _Cur()
    lock = _LockRecorder(cur)
    _install(monkeypatch, _FakeDB(cur), lock)

    data = rollup.runtime_history([1], range_str="6h")
    cpu = data["series"]["1"]["cpu"]
    assert any(v is not None for v in cpu), cpu


def test_runtime_history_aggregates_outside_lock(monkeypatch):
    now = datetime.now(timezone.utc)
    rows = [(1, (now - timedelta(minutes=5)).isoformat(), 10.0, 20.0, 30.0, 90)]
    phase = {"in_lock": False}

    class _Cur:
        def execute(self, sql, params=()):
            return self

        def fetchall(self):
            assert phase["in_lock"], "fetchall 必须发生在锁内"
            return rows

    cur = _Cur()

    class _Guard:
        def __enter__(g):
            phase["in_lock"] = True
            return cur

        def __exit__(g, *a):
            phase["in_lock"] = False
            return False

    class _DB:
        def cursor(self):
            return cur

    _install(monkeypatch, _DB(), _Guard())
    data = rollup.runtime_history([1], range_str="6h")
    assert any(v is not None for v in data["series"]["1"]["cpu"])
