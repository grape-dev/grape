"""Issue #6818：ops/overview（obs_events 任务来源）读健康分只读、锁内不现算。

事故链：/api/obs/events → unified_events → _task_events → get_ops_overview
（`with db_lock:` 全局锁内）逐引擎 get_health_score 默认 allow_compute=True →
读档失败（#6808 缺列）100% 落 _compute_and_persist → 锁内全量快照 + 落表，
单请求持锁 5.8–7.6s。

验收：get_ops_overview 引擎健康分段走只读入口——无档引擎 health_score=None
（空值回退展示），不触发 _compute_and_persist / _persist_score，GET 不写表。
"""
from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))


RID = 96181001


def _user():
    return {"id": 1, "username": "admin", "org_id": 0, "role": "admin"}


def _iso(minutes_ago: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat()


def _row(rid, name, cid, status, last_seen, healthy, installed, host="host-a"):
    """按 dashboard_runtime_rows 的列序构造一行（同 4228 测试的口径）。"""
    return (
        rid, name, cid, status, last_seen, name, healthy, 0, 2, "1.0.0",
        None, None, None, None, host,
        "ok", 0, "", "", 0, installed, "",
    )


def test_ops_overview_health_block_is_readonly(monkeypatch):
    """无档引擎：health_score=None，不现算落表，runtime_health_scores 零写入。"""
    from src.kernel.session_manager import db, db_lock
    from src.domains.insight.routes import dashboard
    from src.domains.runtime import public as rt_public
    from src.domains.runtime.engine import health_scorer

    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM runtime_health_scores WHERE runtime_id=?", (RID,))
        db.commit()

    compute_calls, persist_calls = [], []
    monkeypatch.setattr(rt_public, "dashboard_runtime_rows",
                        lambda *a, **k: [_row(RID, "i6818-rt", 0, "online", _iso(0.2),
                                              healthy=1, installed=1)], raising=True)
    monkeypatch.setattr(dashboard, "get_probe_results",
                        lambda: {"i6818-rt": {"status": "ok", "latency": 1,
                                               "last_probe": _iso(0.2), "error": ""}},
                        raising=True)
    monkeypatch.setattr(health_scorer, "_compute_and_persist",
                         lambda r: compute_calls.append(r) or {}, raising=True)
    monkeypatch.setattr(health_scorer, "_persist_score",
                        lambda d: persist_calls.append(d), raising=True)

    try:
        ops = dashboard.get_ops_overview(repo="", user=_user()) or {}
        entry = (ops.get("runtimes") or {}).get("list") or []
        assert len(entry) == 1
        assert entry[0]["health_score"] is None
        assert compute_calls == []
        assert persist_calls == []
        with db_lock:
            c = db.cursor()
            c.execute("SELECT COUNT(*) FROM runtime_health_scores WHERE runtime_id=?", (RID,))
            assert int(c.fetchone()[0] or 0) == 0
    finally:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM runtime_health_scores WHERE runtime_id=?", (RID,))
            db.commit()
