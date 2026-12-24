
import logging
import sqlite3
from contextlib import contextmanager

import pytest

from src.domains.runtime import public as PUB


def _conn_with_rows():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE task_messages (type TEXT, tool TEXT, input_json TEXT,"
                 " content TEXT, created_at TEXT, seq INTEGER, task_id TEXT)")
    rows = [("message", "", "{}", f"m{i}", "2026-12-03 00:00:00", i, "t_a") for i in (3, 1, 2)]
    rows.append(("message", "", "{}", "other", "2026-12-03 00:00:00", 1, "t_b"))
    conn.executemany("INSERT INTO task_messages VALUES (?,?,?,?,?,?,?)", rows)
    conn.commit()
    return conn


def test_reads_through_any_cursor_and_returns_ascending(monkeypatch):
    conn = _conn_with_rows()
    used = {"n": 0}

    @contextmanager
    def fake_any_cursor(write: bool = False):
        used["n"] += 1
        yield conn.cursor()

    monkeypatch.setattr(PUB, "_any_cursor", fake_any_cursor)
    out = PUB.latest_task_messages("t_a", limit=10)
    assert used["n"] == 1, "必须只经过 _any_cursor() 一次路由"
    assert [m["seq"] for m in out] == [1, 2, 3], "seq 升序"
    assert [m["content"] for m in out] == ["m1", "m2", "m3"], "不得混入其它任务"
    assert PUB.latest_task_messages("t_a", limit=2)[-1]["seq"] == 3


def test_route_failure_logs_and_degrades(monkeypatch, caplog):
    class DomainUnavailable(RuntimeError):
        pass

    @contextmanager
    def broken(write: bool = False):
        raise DomainUnavailable("missing GRAPE_DSN_RUNTIME")
        yield

    monkeypatch.setattr(PUB, "_any_cursor", broken)
    with caplog.at_level(logging.WARNING):
        assert PUB.latest_task_messages("t_a") == []
    assert any("latest_task_messages" in r.message and "t_a" in r.message
               for r in caplog.records), "路由失败必须留 warning，不能静默"


def test_empty_task_id_short_circuits(monkeypatch):
    @contextmanager
    def must_not_run(write: bool = False):
        raise AssertionError("空 task_id 不应触达数据库")
        yield

    monkeypatch.setattr(PUB, "_any_cursor", must_not_run)
    assert PUB.latest_task_messages("") == []


def test_shared_conn_falls_back_to_cursor(monkeypatch):
    from src.domains.runtime.im.outbox import _SharedConn

    class _DbapiLike:
        def __init__(self):
            self.calls = []

        def cursor(self):
            outer = self

            class _Cur:
                def execute(self, *a, **k):
                    outer.calls.append((a, k))

            return _Cur()

    raw = _DbapiLike()
    got = _SharedConn(raw).execute("SELECT 1", (1,))
    assert raw.calls and raw.calls[0][0][0] == "SELECT 1"
    assert got is not None
