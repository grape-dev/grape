"""Issue #6685：派发侧 /tmp 水位门新鲜度判定单元测试。

覆盖四态：新鲜 / 过期 / 缺列 / 查询异常；并验证过期读数 fail-open 放行与
WARNING 限频。
"""
import contextlib
import logging
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from src.domains.runtime.engine import engine_select


class _FakeCursor:
    def __init__(self, rows=None, exc=None):
        self._rows = rows or []
        self._exc = exc

    def execute(self, *_a, **_k):
        if self._exc:
            raise self._exc

    def fetchall(self):
        return self._rows


class _FakeDB:
    def __init__(self, rows=None, exc=None):
        self._cursor = _FakeCursor(rows, exc)

    def cursor(self):
        return self._cursor


def _install_db(monkeypatch, rows=None, exc=None):
    monkeypatch.setattr(
        engine_select, "_db",
        lambda: (_FakeDB(rows=rows, exc=exc), contextlib.nullcontext()))


def _ago(seconds: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()


@pytest.fixture(autouse=True)
def _guard_on(monkeypatch):
    monkeypatch.setenv("DISPATCH_TMP_HEADROOM_GUARD", "on")
    monkeypatch.setenv("DISPATCH_TMP_MAX_USED_RATIO", "0.9")
    monkeypatch.setenv("GRAPE_NODE_TMP_STALE_SECONDS", "3600")
    engine_select._tmp_warn_state.clear()
    yield
    engine_select._tmp_warn_state.clear()


def _member(runtime_id=1, credential_id=11):
    return {"runtime_id": runtime_id, "credential_id": credential_id}


def test_fresh_high_reading_still_blocks(monkeypatch):
    _install_db(monkeypatch, rows=[(11, 90.5, _ago(30))])
    ratios = engine_select._tmp_used_ratios_by_credential([11])
    assert ratios[11]["stale"] is False
    blocked = []
    kept = engine_select._filter_by_tmp_headroom([_member()], ratios, blocked)
    assert kept == []
    assert blocked == [(1, pytest.approx(0.905), pytest.approx(0.9))]


def test_stale_reading_fails_open(monkeypatch):
    _install_db(monkeypatch, rows=[(11, 90.5, _ago(7200))])
    ratios = engine_select._tmp_used_ratios_by_credential([11])
    assert ratios[11]["stale"] is True
    blocked = []
    kept = engine_select._filter_by_tmp_headroom([_member()], ratios, blocked)
    assert kept == [_member()]
    assert blocked == []


def test_missing_last_seen_column_fails_open(monkeypatch):
    _install_db(monkeypatch, exc=sqlite3.OperationalError("no such column: last_seen_at"))
    assert engine_select._tmp_used_ratios_by_credential([11]) is None
    members = [_member()]
    assert engine_select._filter_by_tmp_headroom(members) == members


def test_query_exception_fails_open(monkeypatch):
    _install_db(monkeypatch, exc=RuntimeError("db unavailable"))
    assert engine_select._tmp_used_ratios_by_credential([11]) is None
    members = [_member()]
    assert engine_select._filter_by_tmp_headroom(members) == members


def test_stale_warning_rate_limited_per_runtime(monkeypatch, caplog):
    """1 小时窗口内同一 runtime 的 skip WARNING ≤ 12 条（300s 窗口汇总）。"""
    clock = [0.0]
    monkeypatch.setattr(engine_select._time, "monotonic", lambda: clock[0])
    ratios = {11: {"ratio": 0.95, "last_seen_at": _ago(10), "stale": False}}
    with caplog.at_level(logging.WARNING, logger="devops-bot"):
        for _ in range(100):
            blocked = []
            engine_select._filter_by_tmp_headroom([_member(777, 11)], ratios, blocked)
            assert blocked, "fresh high reading must stay blocked"
            clock[0] += 36.0  # 100 * 36s = 3600s
    lines = [r for r in caplog.records if "engine_select: skip runtime 777" in r.getMessage()]
    assert 0 < len(lines) <= 12, [r.getMessage() for r in lines]