"""Issue #6670/#6507：认领后无会话的任务直接判死（引擎启动失败终态）。

#6670 原方案（回队+拉黑+恢复预算）被 #6507 替代：回队只会被同一坏引擎再认领
再卡住，超阈值即一次性收敛为引擎启动失败终态。no-progress 和 pending_self_report
路径仍保留回队+恢复预算机制。
"""
import json
from datetime import datetime, timedelta, timezone

import pytest

from src.domains.runtime.engine import backend_health, scheduler
from src.domains.runtime.engine import sweep_no_session as sns
from src.domains.runtime.engine.recovery_budget import max_recovery_attempts
from src.kernel.session_manager import db, db_lock

RT = 6670
SEQ = 96670


def _iso(minutes_ago: float = 0) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat()


def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id LIKE 't_6670%'")
        c.execute("DELETE FROM task_messages WHERE task_id LIKE 't_6670%'")
        c.execute("DELETE FROM agent_runtimes WHERE id=?", (RT,))
        c.execute("DELETE FROM events WHERE seq=?", (SEQ,))
        db.commit()


@pytest.fixture(autouse=True)
def _reset():
    _clean()
    yield
    _clean()


def _seed_runtime():
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_runtimes (id, name, credential_id, status, healthy, "
            "installed, busy_slots, max_concurrent, backend_status, circuit_open_until, "
            "circuit_fail_count, circuit_half_open, last_seen_at) "
            "VALUES (?,?,0,'online',1,1,1,4,'','',0,0,?)",
            (RT, "no-session-engine", _iso()))


def _seed_task(tid="t_6670a", *, recovery_attempts=0, attempts=0, errors=None,
               agent_type="coding", pool_tag="coding"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, repo_key, "
            "agent_type, event_type, status, prompt, cwd, skill_files, env_extra, issue_id, "
            "runtime_session_id, started_at, attempts, recovery_attempts, errors, "
            "pool_tag, pool_agent_type, pool_engine_ids, pool_engine_source) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (tid, "sess-" + tid, RT, SEQ, "6670/repo", agent_type, "issue_opened",
             "running", "x", "", "{}", "{}", "#6670", "", _iso(5), attempts,
             recovery_attempts, json.dumps(errors) if errors is not None else None,
             pool_tag, pool_tag, json.dumps([RT]), "scene"))
        c.execute("INSERT OR REPLACE INTO events (seq, repo_key, event_type, status) "
                  "VALUES (?, 'gitcode:6670/repo', 'issue_opened', 'running')", (SEQ,))


def _task_row(tid="t_6670a"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "SELECT status, runtime_id, started_at, attempts, recovery_attempts, "
            "pool_tag, pool_agent_type, pool_engine_ids, pool_engine_source "
            "FROM agent_tasks WHERE id=?", (tid,))
        return c.fetchone()


def _runtime_row():
    with db_lock:
        c = db.cursor()
        c.execute(
            "SELECT healthy, backend_status, backend_reason, circuit_open_until, "
            "circuit_fail_count, busy_slots FROM agent_runtimes WHERE id=?", (RT,))
        return c.fetchone()


def test_no_session_fails_directly_as_engine_start_failure():
    """#6507: 超阈值无会话直接判死，不回队不拉黑。"""
    _seed_runtime()
    _seed_task()

    sns.sweep_claim_without_session_once()

    status, runtime_id, started_at, attempts, recovery, tag, ptype, pool_ids, source = \
        _task_row()
    assert status == "failed", "无会话超阈值必须直接判死（引擎启动失败终态）"
    assert started_at is not None, "判死不清空 started_at（代次守卫需要）"

    _healthy, _status, _reason, _until, _fail_count, busy = _runtime_row()
    assert busy == 0, "判死必须归还并发槽"

    with db_lock:
        assert db.cursor().execute(
            "SELECT status FROM events WHERE seq=?", (SEQ,)).fetchone()[0] == "failed"


def test_within_threshold_not_touched():
    """#6507: 阈值内不判死，保留引擎启动窗口。"""
    _seed_runtime()
    _seed_task()
    with db_lock:
        db.cursor().execute(
            "UPDATE agent_tasks SET started_at=? WHERE id='t_6670a'", (_iso(0),))
        db.commit()

    fixed = sns.sweep_claim_without_session_once()
    assert fixed == 0, "阈值内不得判死"

    row = _task_row()
    assert row[0] == "running"
    assert row[2], "未判死不得清空 started_at"


def test_no_session_does_not_consume_recovery_budget():
    """#6507: 无会话直接判死，不消耗恢复预算（预算只给 no-progress 重派用）。"""
    _seed_runtime()
    _seed_task(recovery_attempts=max_recovery_attempts() - 1)

    sns.sweep_claim_without_session_once()

    row = _task_row()
    assert row[0] == "failed", "无会话超阈值直接判死，不管恢复预算剩多少"
    assert row[4] == max_recovery_attempts() - 1, "直接判死不递增恢复预算"


def test_recover_orphans_fails_no_session_directly():
    """#6507: recover-orphans 的无会话路径也直接判死。"""
    from src.domains.runtime.routes.runtime import runtime_recover_orphans

    _seed_runtime()
    _seed_task(attempts=1)
    with db_lock:
        db.cursor().execute(
            "UPDATE agent_tasks SET started_at=? WHERE id='t_6670a'", (_iso(10),))
        db.commit()

    runtime_recover_orphans(RT, None, credential_id=0)

    row = _task_row()
    assert row[0] == "failed", "recover-orphans 的无会话路径也必须直接判死"


def test_no_progress_requeue_increments_shared_budget():
    _seed_runtime()
    _seed_task(agent_type="sre", pool_tag="sre")
    with db_lock:
        started_at = db.cursor().execute(
            "SELECT started_at FROM agent_tasks WHERE id='t_6670a'").fetchone()[0]
        db.commit()

    ok = scheduler._requeue_no_progress(
        "t_6670a", started_at,
        {"error_code": "NO_PROGRESS_REQUEUE", "task_id": "t_6670a",
         "reason": "no_activity", "silent_sec": 900, "threshold": 600})
    assert ok is True
    row = _task_row()
    assert row[0] == "queued"
    assert row[4] == 1, "no-progress 重派必须递增共享恢复预算"


def test_pending_self_report_no_session_blacklists_and_uses_recovery():
    """pending_self_report 的无会话重派并入统一黑名单与恢复预算。"""
    from src.domains.runtime.engine.scheduler import (
        _sweep_pending_self_report_timeouts)

    _seed_runtime()
    _seed_task()
    with db_lock:
        db.cursor().execute(
            "UPDATE agent_tasks SET status='pending_self_report', issue_session_id='isess-6670', "
            "pending_since=?, started_at=NULL WHERE id='t_6670a'", (_iso(200 / 60),))
        db.commit()

    _sweep_pending_self_report_timeouts()

    row = _task_row()
    assert row[0] == "queued", "无会话的 pending_self_report 应回池改派"
    assert row[1] == 0
    assert row[4] == 1, "该路径也必须消耗统一恢复预算"
    assert backend_health.claim_allowed(RT) is False, "该路径也必须拉黑上次认领引擎"
