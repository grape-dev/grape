from datetime import datetime, timedelta, timezone

import pytest

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.agents.failure_info import (
    ENGINE_START_FAILURE_ERROR_TYPE, engine_never_started,
)
from src.domains.runtime.engine import sweep_no_session as sns

RT = 9111
SEQ = 91117


def _iso(seconds_ago: float = 0) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)).isoformat()


def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id LIKE 't_9111%'")
        c.execute("DELETE FROM task_messages WHERE task_id LIKE 't_9111%'")
        c.execute("DELETE FROM events WHERE seq=?", (SEQ,))
        c.execute("DELETE FROM agent_runtimes WHERE id=?", (RT,))
        db.commit()


@pytest.fixture(autouse=True)
def _reset():
    _clean()
    yield
    _clean()


def _seed(tid: str, seconds_ago: float):
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO agent_runtimes (id, name, credential_id, status, healthy, "
                  "installed, busy_slots, max_concurrent) VALUES (?,?,0,'online',1,1,1,4)",
                  (RT, "devbox-silent-engine"))
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, repo_key, "
            "agent_type, event_type, status, prompt, cwd, skill_files, env_extra, issue_id, "
            "runtime_session_id, started_at, attempts) "
            "VALUES (?,?,?,?,'gitcode:9111/repo','coding','issue_opened','running',"
            "'x','','{}','{}','#9111','',?,0)",
            (tid, "sess9111", RT, SEQ, _iso(seconds_ago)))
        c.execute("INSERT OR REPLACE INTO events (seq, repo_key, event_type, status) "
                  "VALUES (?, 'gitcode:9111/repo', 'issue_opened', 'running')", (SEQ,))
        db.commit()


def _add_message(tid: str, seconds_ago: float):
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO task_messages (task_id, seq, type, content, created_at) "
                  "VALUES (?,?,?,?,?)",
                  (tid, 1, "reasoning", "long pytest silence", _iso(seconds_ago)))
        db.commit()


def _status(tid: str) -> str:
    with db_lock:
        c = db.cursor()
        c.execute("SELECT status FROM agent_tasks WHERE id=?", (tid,))
        return c.fetchone()[0]


def test_predicate_requires_both_empty_session_and_no_message():
    assert engine_never_started("", None) is True
    assert engine_never_started("   ", "") is True
    assert engine_never_started("", "2026-12-23T20:11:23+00:00") is False
    assert engine_never_started("ses_123", None) is False


def test_sweeper_keeps_running_task_that_already_reported_messages():
    _seed("t_9111a", seconds_ago=300)
    _add_message("t_9111a", seconds_ago=240)

    fixed = sns.sweep_claim_without_session_once()

    assert fixed == 0, "已有 task_messages 证据的任务不得被判引擎启动失败"
    assert _status("t_9111a") == "running", "静默回收应交给普通孤儿/僵死路径"


def test_sweeper_still_fails_task_with_zero_messages():
    _seed("t_9111b", seconds_ago=300)

    fixed = sns.sweep_claim_without_session_once()

    assert fixed == 1
    with db_lock:
        c = db.cursor()
        c.execute("SELECT status, result_text FROM agent_tasks WHERE id='t_9111b'")
        status, result_text = c.fetchone()
        c.execute("SELECT failure_info FROM events WHERE seq=?", (SEQ,))
        info = c.fetchone()[0] or "{}"
    assert status == "failed"
    assert "runtime_session_id empty" in (result_text or "")
    assert ENGINE_START_FAILURE_ERROR_TYPE in info
