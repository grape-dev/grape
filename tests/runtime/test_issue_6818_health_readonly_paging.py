"""Issue #6818：健康分读路径只读契约 + 快照分页聚合。

事故链：/api/obs/events（持全局 db_lock）内逐引擎 get_health_score 默认
allow_compute=True → 读档失败（#6808 缺列）100% 落 _compute_and_persist →
锁内全量快照 + 落表，单请求持锁 5.8–7.6s。

验收（Spec）：
- 只读入口 read_health_score：无档返回 None 且不写 runtime_health_scores；
  有档返回现值且不回写（GET 不写表）。
- _snapshot_task_rows 分页取行：行数超过页大小时，聚合计数与口径不变。
"""
from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.engine import health_scorer


RID = 96818001


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM runtime_health_scores WHERE runtime_id IN "
                  "(SELECT id FROM agent_runtimes WHERE name='i6818-rt')")
        c.execute("DELETE FROM agent_tasks WHERE runtime_id IN "
                  "(SELECT id FROM agent_runtimes WHERE name='i6818-rt')")
        c.execute("DELETE FROM agent_runtimes WHERE name='i6818-rt'")
        db.commit()


def _seed_runtime():
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_runtimes (name, display_name, credential_id, status, "
            "healthy, installed, last_seen_at) VALUES ('i6818-rt', 'i6818-rt', 1, "
            "'online', 1, 1, ?)", (_now_iso(),))
        c.execute("SELECT id FROM agent_runtimes WHERE name='i6818-rt'")
        row = c.fetchone()
        db.commit()
    return int(row[0])


def _score_rows(rid: int) -> int:
    with db_lock:
        c = db.cursor()
        c.execute("SELECT COUNT(*) FROM runtime_health_scores WHERE runtime_id=?", (rid,))
        return int(c.fetchone()[0] or 0)


def test_read_health_score_no_record_returns_none_and_writes_nothing():
    """无档 → None；read_health_score 不触发现算落表（GET 不写表）。"""
    _clean()
    rid = _seed_runtime()
    try:
        before = _score_rows(rid)
        assert before == 0
        from src.domains.runtime.public import read_health_score
        data = read_health_score(rid)
        assert data is None
        assert _score_rows(rid) == 0
    finally:
        _clean()


def test_read_health_score_existing_row_returns_value_without_write():
    """有档 → 返回现值；updated_at 不被回写（读路径零写入）。"""
    _clean()
    rid = _seed_runtime()
    try:
        stamped = "2020-01-01T00:00:00+00:00"
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT OR REPLACE INTO runtime_health_scores "
                "(runtime_id, health_score, total_tasks, failed_tasks, completed_tasks, "
                "consecutive_failures, failure_rate, last_status, window_days, updated_at) "
                "VALUES (?, 77, 30, 3, 27, 0, 0.1, 'completed', 7, ?)", (rid, stamped))
            db.commit()
        from src.domains.runtime.public import read_health_score
        data = read_health_score(rid)
        assert data is not None
        assert data["health_score"] == 77
        assert data["total_tasks"] == 30
        with db_lock:
            c = db.cursor()
            c.execute("SELECT updated_at FROM runtime_health_scores WHERE runtime_id=?", (rid,))
            assert c.fetchone()[0] == stamped
    finally:
        _clean()


def test_get_health_score_allow_compute_false_never_persists(monkeypatch):
    """allow_compute=False 时即便读档异常也不落 _compute_and_persist。"""
    _clean()
    rid = _seed_runtime()
    calls = []
    monkeypatch.setattr(health_scorer, "_compute_and_persist",
                        lambda r: calls.append(r) or {}, raising=True)
    try:
        out = health_scorer.get_health_score(rid, allow_compute=False)
        assert out is None
        assert calls == []
        assert _score_rows(rid) == 0
    finally:
        _clean()


def _seed_terminal_rows(rid: int, n: int, status: str = "completed"):
    """窗口内终态行（created_at 为 T 格式 UTC，与生产写入口径一致）。"""
    base = datetime.now(timezone.utc) - timedelta(minutes=1)
    with db_lock:
        c = db.cursor()
        for i in range(n):
            ts = (base - timedelta(seconds=i)).isoformat()
            c.execute(
                "INSERT INTO agent_tasks (agent_session_id, runtime_id, attempts, status, "
                "created_at, prompt, completed_at, exit_code) "
                "VALUES (1, ?, 1, ?, ?, 'p', ?, 0)", (rid, status, ts, ts))
        db.commit()


def test_snapshot_task_rows_paginated_keeps_aggregate_semantics(monkeypatch):
    """键集分页取行：页大小切成 3、行数 11 → 全量行都取到，聚合口径不回退。"""
    _clean()
    rid = _seed_runtime()
    _seed_terminal_rows(rid, 11)
    try:
        monkeypatch.setattr(health_scorer, "_SNAPSHOT_PAGE_SIZE", 3, raising=False)
        window = health_scorer._to_sql_utc(health_scorer._window_start())
        rows, last_status, _zero = health_scorer._snapshot_task_rows(rid, window)
        assert len(rows) == 11
        stats = health_scorer._fetch_task_stats(rid)
        assert stats["total"] == 11
        assert stats["completed"] == 11
        assert stats["failed"] == 0
        assert last_status == "completed"
    finally:
        _clean()


def test_snapshot_task_rows_keyset_ties_across_pages(monkeypatch):
    """并列 completed_at 跨页边界：按键集 (completed_at, id) 不漏取不重取。"""
    _clean()
    rid = _seed_runtime()
    tied = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    with db_lock:
        c = db.cursor()
        for i in range(7):
            c.execute(
                "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, attempts, status, "
                "created_at, prompt, completed_at, exit_code) "
                "VALUES (?, 1, ?, 1, 'completed', ?, 'p', ?, 0)",
                (f"i6818-tie-{i}", rid, tied, tied))
        db.commit()
    try:
        monkeypatch.setattr(health_scorer, "_SNAPSHOT_PAGE_SIZE", 2, raising=False)
        window = health_scorer._to_sql_utc(health_scorer._window_start())
        rows, _last, _zero = health_scorer._snapshot_task_rows(rid, window)
        assert len(rows) == 7
        assert len({r[4] for r in rows}) == 7
        stats = health_scorer._fetch_task_stats(rid)
        assert stats["total"] == 7
        assert stats["completed"] == 7
    finally:
        _clean()



def test_snapshot_task_rows_page_failure_returns_empty_snapshot(monkeypatch):
    _clean()
    rid = _seed_runtime()
    _seed_terminal_rows(rid, 5)
    seen = {"pages": 0}

    class _FailingCursor:
        def __init__(self, inner):
            self._inner = inner

        def execute(self, sql, params=()):
            if "FROM agent_tasks" in sql and "LIMIT ?" in sql:
                seen["pages"] += 1
                if seen["pages"] >= 2:
                    raise RuntimeError("injected page failure")
            return self._inner.execute(sql, params)

        def fetchall(self):
            return self._inner.fetchall()

        def fetchone(self):
            return self._inner.fetchone()

    class _FailingDb:
        def cursor(self):
            return _FailingCursor(db.cursor())

    try:
        monkeypatch.setattr(health_scorer, "_SNAPSHOT_PAGE_SIZE", 2, raising=False)
        monkeypatch.setattr(health_scorer, "_db", lambda: _FailingDb())
        window = health_scorer._to_sql_utc(health_scorer._window_start())
        rows, last_status, zero_delivery = health_scorer._snapshot_task_rows(rid, window)
        assert seen["pages"] >= 2
        assert rows == []
        assert last_status == ""
        assert zero_delivery == 0
    finally:
        _clean()


def test_snapshot_task_rows_pages_all_statuses_and_null_completed(monkeypatch):
    _clean()
    rid = _seed_runtime()
    base = datetime.now(timezone.utc) - timedelta(minutes=1)
    statuses = ("completed", "failed", "cancelled", "timeout_failed")
    with db_lock:
        c = db.cursor()
        for i in range(12):
            status = statuses[i % len(statuses)]
            created = (base - timedelta(seconds=i)).isoformat()
            completed = None if i % 5 == 0 else created
            c.execute(
                "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, attempts, status, "
                "created_at, prompt, completed_at, exit_code) "
                "VALUES (?, 1, ?, 1, ?, ?, 'p', ?, 0)",
                (f"i6818-mixed-{i}", rid, status, created, completed))
        db.commit()
    try:
        monkeypatch.setattr(health_scorer, "_SNAPSHOT_PAGE_SIZE", 2, raising=False)
        window = health_scorer._to_sql_utc(health_scorer._window_start())
        rows, last_status, _zero = health_scorer._snapshot_task_rows(rid, window)
        assert len(rows) == 12
        assert {r.status for r in rows} == set(statuses)
        completed_times = [r.completed_at for r in rows if r.completed_at is not None]
        assert completed_times == sorted(completed_times, reverse=True)
        assert rows[-1].completed_at is None
        stats = health_scorer._fetch_task_stats(rid)
        assert stats["total"] == 12
        assert stats["failed"] == 6
        assert stats["completed"] == 3
        assert last_status is not None
    finally:
        _clean()
