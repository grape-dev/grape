"""Issue #6466 S4：停摆扫描在子进程活跃时跳过回炉（路径级）。

子进程有 CPU 推进（npm install 等长命令）时，任务无有效进展不应被判停摆回炉；
子进程无活动时语义不变，仍按原判据回炉。任务总超时由 timeout sweep 收口。
"""
import json
import os
import time
from datetime import datetime, timedelta, timezone

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.api.db_setup import init_database
from src.kernel.session_manager import db, db_lock

init_database()

RK = "gitcode:issue6466/child"
SEQ_BASE = 96466


def _iso_ago(seconds):
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()


def _seed_task(tid, seq, started_secs_ago=900):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id=?", (tid,))
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, agent_type, "
            "status, prompt, cwd, skill_files, env_extra, skill, event_seq, started_at, errors) "
            "VALUES (?,?,0,?,'coding','running','x','','{}','{}','coding',?,?,NULL)",
            (tid, "sess-" + tid, RK, seq, _iso_ago(started_secs_ago)))
        c.execute("DELETE FROM events WHERE seq=?", (seq,))
        c.execute(
            "INSERT INTO events (seq, repo_key, event_type, agent_type, status, summary, result) "
            "VALUES (?,?,?,'coding','running','A2A: → coding','')",
            (seq, RK, "a2a_event"))
        db.commit()


def _task_row(tid):
    with db_lock:
        return db.cursor().execute(
            "SELECT status, errors FROM agent_tasks WHERE id=?", (tid,)).fetchone()


def _codes(raw):
    try:
        return [e.get("error_code") for e in json.loads(raw or "[]") if isinstance(e, dict)]
    except (TypeError, ValueError):
        return []


def _clear_no_progress_env(monkeypatch):
    for key in ("RUNTIME_NO_PROGRESS_TIMEOUT", "RUNTIME_NO_PROGRESS_RETRIES",
                "RUNTIME_NO_PROGRESS_ENABLED", "RUNTIME_NO_PROGRESS_REPEAT_STEPS"):
        monkeypatch.delenv(key, raising=False)


def test_child_activity_skips_stall_requeue(monkeypatch):
    from src.domains.runtime.engine import child_activity, scheduler

    _clear_no_progress_env(monkeypatch)
    monkeypatch.setattr(child_activity, "child_activity_active", lambda *_a, **_k: True)
    tid, seq = "t_i6466_child_active", SEQ_BASE + 1
    _seed_task(tid, seq)

    scheduler._sweep_no_progress_tasks(now_epoch=time.time())

    status, errors = _task_row(tid)
    assert status == "running"
    assert "NO_PROGRESS_CHILD_ACTIVE" in _codes(errors)
    assert "NO_PROGRESS_REQUEUE" not in _codes(errors)


def test_no_child_activity_still_requeues(monkeypatch):
    from src.domains.runtime.engine import child_activity, scheduler

    _clear_no_progress_env(monkeypatch)
    monkeypatch.setattr(child_activity, "child_activity_active", lambda *_a, **_k: False)
    tid, seq = "t_i6466_child_idle", SEQ_BASE + 2
    _seed_task(tid, seq)

    scheduler._sweep_no_progress_tasks(now_epoch=time.time())

    status, errors = _task_row(tid)
    assert status == "queued"
    assert "NO_PROGRESS_REQUEUE" in _codes(errors)