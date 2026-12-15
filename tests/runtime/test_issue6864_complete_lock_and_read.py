"""Issue #6864 收口路径行为回归：行锁等待有界化 + 健康分缺列降级读。

覆盖：
1. set_task_signal 在 db-busy（locked/1205）时必须上抛（#5439/#6292 口径），
   不得吞成 False → 路由回 already 假成功（BASE 上吞 → 红）；
2. 存量库缺 zero_delivery_tasks 列时 get_health_score 降级旧列集读档、
   不落入 _compute_and_persist 现算风暴（BASE 上 1054 → 现算 → 红）。
"""
import contextlib
import sqlite3

import pytest

from src.domains.runtime.engine import health_scorer as hs
from src.domains.runtime.engine import service


class _RaisingConn:
    """所有 execute 都抛 db-busy 的假 _rt_db（模拟 InnoDB 行锁等待超时）。"""

    def cursor(self):
        return _RaisingCursor()

    def commit(self):
        pass

    def rollback(self):
        pass


class _RaisingCursor:
    def execute(self, *a, **k):
        raise sqlite3.OperationalError("database is locked")


def test_set_task_signal_raises_db_busy(monkeypatch):
    monkeypatch.setattr(service, "_rt_db", _RaisingConn())
    with pytest.raises(sqlite3.OperationalError):
        service.set_task_signal("t6864", "self_reported", "x")


_OLD_SCORES_DDL = """
CREATE TABLE runtime_health_scores (
    runtime_id          INTEGER PRIMARY KEY,
    health_score        INTEGER NOT NULL DEFAULT 100,
    total_tasks         INTEGER NOT NULL DEFAULT 0,
    failed_tasks        INTEGER NOT NULL DEFAULT 0,
    completed_tasks     INTEGER NOT NULL DEFAULT 0,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    failure_rate        REAL NOT NULL DEFAULT 0.0,
    last_status         TEXT DEFAULT '',
    window_days         INTEGER NOT NULL DEFAULT 7,
    updated_at          TEXT DEFAULT (datetime('now'))
)"""


@pytest.fixture
def legacy_scores_db(monkeypatch):
    conn = sqlite3.connect(":memory:")
    conn.execute(_OLD_SCORES_DDL)
    conn.execute(
        "INSERT INTO runtime_health_scores (runtime_id, health_score, last_status) "
        "VALUES (7, 88, 'failed')")
    conn.commit()
    monkeypatch.setattr(hs, "_db", lambda: conn)
    monkeypatch.setattr(hs, "_lock", contextlib.nullcontext)
    yield conn
    conn.close()


def test_get_health_score_legacy_schema_no_compute_storm(legacy_scores_db, monkeypatch):
    computed = []
    monkeypatch.setattr(hs, "_compute_and_persist",
                        lambda rid: computed.append(rid) or None)
    data = hs.get_health_score(7, allow_compute=True)
    assert data is not None, "缺列降级读必须返回已有档，不得 1054 后转 None/现算"
    assert data["health_score"] == 88
    assert data["zero_delivery_tasks"] == 0
    assert not computed, "缺列触发 _compute_and_persist 现算风暴（Issue #6864 现场 69 次/40min）"
