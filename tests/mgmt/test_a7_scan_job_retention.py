"""A7：scan job 台账（worker_jobs 中 job_type='scan' 的行）保留期清理。

钉死五条：
1. 只删终态（succeeded/failed）且早于保留期的行；近期待删终态与 queued/running
   **永不**按时间删（活跃行先由 ``_expire_stale_scan_jobs`` 判 failed 再进入清理）；
2. 保留期解析：SCAN_JOB_RETENTION_DAYS → PROBE_EVENT_RETENTION_DAYS → 默认 30 天；
   非法值逐级回落，0/负值收敛到 1 天（与事件清理 max(1, ...) 同口径）；
3. 清理挂在既有 1h 节流维护循环上：``_maybe_purge_probe_events`` 会带起 scan 台账清理；
4. scan 状态轮询路径（``_expire_stale_scan_jobs``）同样会触发；
5. 同一节流窗口内只清理一次（入口多不加频）。
"""
import time
from datetime import datetime, timedelta, timezone

_PID = "a7-retention-provider"


def _iso(days_ago: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat()


def _insert(job_id: str, status: str, days_ago: float, provider_id: str = _PID) -> None:
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO grape_t_sandbox_worker_jobs "
                  "(id, provider_id, template_db_id, status, job_type, scan_total, "
                  "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
                  (job_id, provider_id, "", status, "scan", 0,
                   _iso(days_ago), _iso(days_ago)))
        db.commit()


def _all_rows() -> dict:
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("SELECT id, status FROM grape_t_sandbox_worker_jobs WHERE job_type='scan'")
        return {r[0]: r[1] for r in c.fetchall()}


def _cleanup() -> None:
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_t_sandbox_worker_jobs "
                  "WHERE job_type='scan' AND provider_id=?", (_PID,))
        c.execute("DELETE FROM grape_t_sandbox_worker_jobs "
                  "WHERE job_type='scan' AND id LIKE ?", ("a7-%",))
        db.commit()


def test_purge_deletes_only_old_terminal_rows():
    from src.domains.mgmt.public import purge_sandbox_scan_jobs
    _cleanup()
    try:
        _insert("a7-old-ok", "succeeded", 40)
        _insert("a7-old-failed", "failed", 40)
        _insert("a7-recent-ok", "succeeded", 1)
        _insert("a7-old-queued", "queued", 40)
        _insert("a7-old-running", "running", 40)
        before = _all_rows()
        n = purge_sandbox_scan_jobs(30)
        left = _all_rows()
        assert n == len(before) - len(left) and n >= 2, \
            "purged 数必须与真实删除行数一致（幂等可对账）"
        assert "a7-old-ok" not in left and "a7-old-failed" not in left
        assert left.get("a7-recent-ok") == "succeeded", "保留期内终态行不得被删"
        assert left.get("a7-old-queued") == "queued", "queued 活跃行永不按时间删"
        assert left.get("a7-old-running") == "running", "running 活跃行永不按时间删"
    finally:
        _cleanup()


def test_purge_is_idempotent():
    from src.domains.mgmt.public import purge_sandbox_scan_jobs
    _cleanup()
    try:
        _insert("a7-old-ok2", "succeeded", 40)
        purge_sandbox_scan_jobs(30)
        assert purge_sandbox_scan_jobs(30) == 0
    finally:
        _cleanup()


def test_retention_days_resolution(monkeypatch):
    from src.domains.mgmt.admin import global_workers_templates as tpl
    monkeypatch.delenv("SCAN_JOB_RETENTION_DAYS", raising=False)
    monkeypatch.delenv("PROBE_EVENT_RETENTION_DAYS", raising=False)
    assert tpl._scan_job_retention_days() == 30, "默认复用 A7 的 30 天口径"

    monkeypatch.setenv("PROBE_EVENT_RETENTION_DAYS", "45")
    assert tpl._scan_job_retention_days() == 45, "未单独配置时复用 PROBE_EVENT_RETENTION_DAYS"

    monkeypatch.setenv("SCAN_JOB_RETENTION_DAYS", "7")
    assert tpl._scan_job_retention_days() == 7, "独立环境变量优先"

    monkeypatch.setenv("SCAN_JOB_RETENTION_DAYS", "bad")
    assert tpl._scan_job_retention_days() == 45, "非法独立值回落 PROBE 口径"

    monkeypatch.setenv("PROBE_EVENT_RETENTION_DAYS", "16d")
    assert tpl._scan_job_retention_days() == 30, "两级都非法时回落默认 30"

    monkeypatch.setenv("SCAN_JOB_RETENTION_DAYS", "0")
    assert tpl._scan_job_retention_days() == 1, "0 收敛到 1 天，不静默关闭清理"


def test_purge_throttled_to_maintenance_interval(monkeypatch):
    from src.domains.mgmt import public
    from src.domains.mgmt.admin import global_workers_templates as tpl
    calls = []
    monkeypatch.setattr(public, "purge_sandbox_scan_jobs",
                        lambda days: calls.append(days) or 0)
    monkeypatch.setattr(tpl, "_SCAN_JOB_PURGE_LAST", 0.0)
    tpl._maybe_purge_scan_jobs()
    tpl._maybe_purge_scan_jobs()
    assert len(calls) == 1, "同一节流窗口内只清一次"
    monkeypatch.setattr(tpl, "_SCAN_JOB_PURGE_LAST",
                        time.time() - tpl.maintenance_purge_interval_sec() - 1)
    tpl._maybe_purge_scan_jobs()
    assert len(calls) == 2, "超过节流窗口后再次清理"


def test_wired_into_existing_maintenance_loop(monkeypatch):
    """A7 要求接在既有节流维护循环上，而不是新开一个后台线程。"""
    from src.domains.mgmt import public
    from src.domains.mgmt.admin import global_workers_probe as probe
    from src.domains.mgmt.admin import global_workers_templates as tpl
    purged = {"events": 0, "scan": 0}
    monkeypatch.setattr(public, "purge_sandbox_worker_job_events", lambda days: 0)
    monkeypatch.setattr(tpl, "_maybe_purge_scan_jobs",
                        lambda: purged.__setitem__("scan", purged["scan"] + 1))
    monkeypatch.setattr(probe, "_PROBE_EVENT_PURGE_LAST", 0.0)
    probe._maybe_purge_probe_events()
    assert purged["scan"] == 1, "probe 维护循环必须带起 scan 台账清理"


def test_wired_into_scan_poll_path(monkeypatch):
    from src.domains.mgmt.admin import global_workers_templates as tpl
    called = []
    monkeypatch.setattr(tpl, "_maybe_purge_scan_jobs", lambda: called.append(1))
    tpl._expire_stale_scan_jobs(_PID)
    assert called == [1], "scan 状态轮询路径也要触发清理（实际频率由节流收敛）"