"""PR #2845 审查意见回归：latest_task_messages 统一走 `_any_cursor()` 路由（Issue #4375）。

钉死的口径（架构审查 Medium A8 / QA CS1-14）：
1. 读路径只经过仓内唯一路由原语 `_any_cursor()`，不再自带
   `uses_own_dsn ? 域连接 : 进程库` 的第二套判定（原来还有重复 import 别名）；
2. 路由失败（三库缺 DSN → DomainUnavailable 等）必须留 warning 再降级为 []，
   不允许静默返回（QA CS3-02：静默 except 等于丢可观测性）；
3. 命中的数据仍按 seq 升序返回，limit 生效。
"""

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
        yield  # pragma: no cover

    monkeypatch.setattr(PUB, "_any_cursor", broken)
    with caplog.at_level(logging.WARNING):
        assert PUB.latest_task_messages("t_a") == []
    assert any("latest_task_messages" in r.message and "t_a" in r.message
               for r in caplog.records), "路由失败必须留 warning，不能静默"


def test_empty_task_id_short_circuits(monkeypatch):
    @contextmanager
    def must_not_run(write: bool = False):  # pragma: no cover
        raise AssertionError("空 task_id 不应触达数据库")
        yield

    monkeypatch.setattr(PUB, "_any_cursor", must_not_run)
    assert PUB.latest_task_messages("") == []


def test_shared_conn_falls_back_to_cursor(monkeypatch):
    """outbox `_SharedConn`：DBAPI 连接没有 .execute 时走 cursor()（PR #2845 CS3-02）。"""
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