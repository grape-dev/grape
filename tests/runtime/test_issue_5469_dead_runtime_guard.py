"""Issue #5469: sweeper dead-runtime 判据补重启护栏、二次心跳证据与批量熔断。

回归背景：控制面抖动/重启窗口内，任务级 sweeper 仅凭一次 `agent_runtimes.status='online'`
快照就批量把在途任务置 failed（同秒 32 条、横跨 14 台 runtime）。本文件钉住修复后的边界：
护栏窗口不判死、二次复核取证、批量离线熔断、真实离线可读回收、queued/长超时兜底保留。
"""
import logging
import time
from datetime import datetime, timedelta, timezone

import pytest

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.engine import cleanup

_TASK_PREFIX = "t_i5469_"
_RUNTIME_PREFIX = "i5469_"
_RK = "gitcode:i5469/r"


def _iso(minutes_ago: float = 0, hours_ago: float = 0) -> str:
    return (datetime.now(timezone.utc)
            - timedelta(minutes=minutes_ago, hours=hours_ago)).isoformat()


_DEAD_OLD = _iso(minutes_ago=60)
_LONG_OLD = _iso(hours_ago=24)


@pytest.fixture(autouse=True)
def _past_restart_window(monkeypatch):
    monkeypatch.setattr(cleanup, "_PROCESS_STARTED_AT", time.time() - 3600)
    monkeypatch.setenv("SWEEPER_RESTART_GRACE_MINUTES", "10")


@pytest.fixture(autouse=True)
def _clean_db():
    def _cleanup_rows():
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM agent_tasks WHERE id LIKE ?", (_TASK_PREFIX + "%",))
            c.execute("DELETE FROM agent_runtimes WHERE name LIKE ?", (_RUNTIME_PREFIX + "%",))
            c.execute("DELETE FROM events WHERE repo_key=?", (_RK,))
            db.commit()

    _cleanup_rows()
    yield
    _cleanup_rows()


def _mk_runtime(rid: int, status: str, last_seen_at):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_runtimes (id, name, status, last_seen_at, credential_id) "
            "VALUES (?, ?, ?, ?, 0)",
            (rid, f"{_RUNTIME_PREFIX}{rid}", status, last_seen_at))
        db.commit()


def _mk_task(tid: str, rid: int, status: str = "running", started_at=_DEAD_OLD,
             created_at=_DEAD_OLD):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, status, "
            "prompt, created_at, started_at, repo_key, issue_id, agent_type, "
            "stream_ended, self_reported) "
            "VALUES (?, 'sess', ?, NULL, ?, 'p', ?, ?, ?, '#5469', 'vod', 0, 0)",
            (tid, rid, status, created_at, started_at, _RK))
        db.commit()


def _status(tid: str):
    with db_lock:
        row = db.cursor().execute(
            "SELECT status, result_text FROM agent_tasks WHERE id=?", (tid,)).fetchone()
    return row


def _run_sweep():
    return cleanup.sweep_stuck_agent_tasks_once(
        queued_stale_minutes=10, dead_runtime_minutes=10, long_running_minutes=360)


def test_restart_grace_skips_dead_runtime_but_not_queued(monkeypatch):
    monkeypatch.setattr(cleanup, "_PROCESS_STARTED_AT", time.time())
    _mk_runtime(95460, "offline", _DEAD_OLD)
    _mk_task("t_i5469_grace", 95460)
    _mk_task("t_i5469_grace_q", 0, status="queued", started_at=None)
    _run_sweep()
    assert _status("t_i5469_grace")[0] == "running", "护栏窗口内 offline runtime 不得判死"
    assert _status("t_i5469_grace_q")[0] == "failed", "queued 超时兜底不受护栏影响"


def test_recent_heartbeat_defers_dead_runtime():
    _mk_runtime(95461, "offline", _iso(minutes_ago=1))
    _mk_task("t_i5469_recent", 95461)
    _run_sweep()
    assert _status("t_i5469_recent")[0] == "running", "最近有心跳应转下轮复查"


def test_missing_runtime_record_defers():
    _mk_task("t_i5469_missing", 95462)
    _run_sweep()
    assert _status("t_i5469_missing")[0] == "running", "runtime 记录缺失属证据不足，不得判死"


def test_confirmed_offline_stale_runtime_fails_with_readable_reason():
    _mk_runtime(95463, "offline", _DEAD_OLD)
    _mk_task("t_i5469_dead", 95463)
    _run_sweep()
    row = _status("t_i5469_dead")
    assert row[0] == "failed"
    assert "#95463" in row[1]
    assert "最后心跳" in row[1]
    assert "二次复核" in row[1]


def test_online_second_check_defers():
    _mk_runtime(95464, "online", _DEAD_OLD)
    _mk_task("t_i5469_online", 95464)
    _run_sweep()
    assert _status("t_i5469_online")[0] == "running", "二次复核在线不得判死"


def test_batch_offline_alerts_and_still_recycles_confirmed(caplog):
    caplog.set_level(logging.ERROR, logger="devops-bot")
    for i, rid in enumerate((95465, 95466, 95467)):
        _mk_runtime(rid, "offline", _DEAD_OLD)
        _mk_task(f"t_i5469_batch_{i}", rid)
    _run_sweep()
    for i in range(3):
        assert _status(f"t_i5469_batch_{i}")[0] == "failed", "确认离线任务仍应按证据回收"
    messages = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    assert any("batch alert" in m and "95465" in m for m in messages)
    assert any("confirmed offline" in m for m in messages)
    assert not any("runtime(s) offline in one round" in m for m in messages), "日志不得把候选一律称 offline"


def test_batch_flap_recent_heartbeats_not_killed(caplog):
    # 控制面抖动：首轮快照多台显示 offline，但 last_seen 仍新鲜 → 二次复核不确认，
    # 整批保持非终态转下轮，且不触发批量告警（Issue #5469 原始 32 任务同秒场景）。
    caplog.set_level(logging.ERROR, logger="devops-bot")
    for i, rid in enumerate((95480, 95481, 95482)):
        _mk_runtime(rid, "offline", _iso(minutes_ago=1))
        _mk_task(f"t_i5469_flap_{i}", rid)
    _run_sweep()
    for i in range(3):
        assert _status(f"t_i5469_flap_{i}")[0] == "running", "心跳新鲜不得批量判死"
    messages = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    assert not any("batch alert" in m for m in messages), "未确认离线不应触发批量告警"


def test_batch_threshold_zero_disables_alert(monkeypatch, caplog):
    caplog.set_level(logging.ERROR, logger="devops-bot")
    monkeypatch.setenv("SWEEPER_DEAD_RUNTIME_BATCH_THRESHOLD", "0")
    for i, rid in enumerate((95490, 95491, 95492)):
        _mk_runtime(rid, "offline", _DEAD_OLD)
        _mk_task(f"t_i5469_nothr_{i}", rid)
    _run_sweep()
    for i in range(3):
        assert _status(f"t_i5469_nothr_{i}")[0] == "failed"
    messages = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    assert not any("batch alert" in m for m in messages), "阈值<=0 应关闭批量告警"


def test_batch_offline_below_threshold_still_recycles():
    _mk_runtime(95468, "offline", _DEAD_OLD)
    _mk_task("t_i5469_single_a", 95468)
    _mk_runtime(95469, "offline", _DEAD_OLD)
    _mk_task("t_i5469_single_b", 95469)
    _run_sweep()
    assert _status("t_i5469_single_a")[0] == "failed"
    assert _status("t_i5469_single_b")[0] == "failed"


def test_long_running_fallback_survives_grace(monkeypatch):
    monkeypatch.setattr(cleanup, "_PROCESS_STARTED_AT", time.time())
    _mk_runtime(95470, "offline", _LONG_OLD)
    _mk_task("t_i5469_long", 95470, started_at=_LONG_OLD)
    _run_sweep()
    row = _status("t_i5469_long")
    assert row[0] == "failed"
    assert "超长未收敛" in row[1], "长超时兜底不受护栏/证据二次复核影响"


def test_recovered_heartbeat_keeps_task_alive():
    _mk_runtime(95471, "offline", _iso(minutes_ago=2))
    _mk_task("t_i5469_recovered", 95471)
    _run_sweep()
    assert _status("t_i5469_recovered")[0] == "running"
    with db_lock:
        db.cursor().execute(
            "UPDATE agent_runtimes SET status='online', last_seen_at=? WHERE id=?",
            (_iso(), 95471))
        db.commit()
    _run_sweep()
    assert _status("t_i5469_recovered")[0] == "running"
