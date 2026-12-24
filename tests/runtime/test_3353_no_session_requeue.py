import json
from datetime import datetime, timedelta, timezone

import pytest

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.agents.failure_info import ENGINE_START_FAILURE_ERROR_TYPE
from src.domains.runtime.engine import sweep_no_session as sns

RT = 9401
SEQ = 9433


def _iso(seconds_ago: float = 0) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)).isoformat()


def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id LIKE 't_3353%'")
        c.execute("DELETE FROM task_messages WHERE task_id LIKE 't_3353%'")
        c.execute("DELETE FROM events WHERE seq=?", (SEQ,))
        c.execute("DELETE FROM agent_runtimes WHERE id=?", (RT,))
        db.commit()


def _seed(attempts: int = 0, seconds_ago: float = 300):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_runtimes WHERE id=?", (RT,))
        c.execute("INSERT INTO agent_runtimes (id, name, credential_id, status, healthy, "
                  "installed, busy_slots, max_concurrent) VALUES (?,?,0,'online',1,1,1,4)",
                  (RT, "no-session-engine"))
        c.execute("DELETE FROM agent_tasks WHERE id='t_3353a'")
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, repo_key, "
            "agent_type, event_type, status, prompt, cwd, skill_files, env_extra, issue_id, "
            "runtime_session_id, started_at, attempts) "
            "VALUES ('t_3353a','sess3353',?,?,'3353/repo','coding','issue_opened','running',"
            "'x','','{}','{}','#3353','',?,?)",
            (RT, SEQ, _iso(seconds_ago), attempts))
        c.execute("INSERT OR REPLACE INTO events (seq, repo_key, event_type, status) "
                  "VALUES (?, 'gitcode:3353/repo', 'issue_opened', 'running')", (SEQ,))
        db.commit()


def _task_row():
    with db_lock:
        c = db.cursor()
        c.execute("SELECT status, attempts, started_at, result_text "
                  "FROM agent_tasks WHERE id='t_3353a'")
        return c.fetchone()


def _busy_slots():
    with db_lock:
        c = db.cursor()
        c.execute("SELECT busy_slots FROM agent_runtimes WHERE id=?", (RT,))
        return c.fetchone()[0]


def _event_row():
    with db_lock:
        c = db.cursor()
        c.execute("SELECT status, failure_info FROM events WHERE seq=?", (SEQ,))
        return c.fetchone()


@pytest.fixture(autouse=True)
def _reset():
    _clean()
    yield
    _clean()


def test_over_threshold_without_session_fails_as_engine_start_failure():
    _seed(attempts=0, seconds_ago=300)
    fixed = sns.sweep_claim_without_session_once()

    assert fixed == 1
    status, attempts, _started, result_text = _task_row()
    assert status == "failed", "无会话超阈值必须直接落终态，不得再回队重派"
    assert int(attempts) == 0, "判死不消耗重试次数"
    assert "runtime_session_id empty" in (result_text or "")
    assert _busy_slots() == 0, "判死必须归还引擎并发槽"

    ev_status, failure_info = _event_row()
    assert ev_status == "failed"
    info = json.loads(failure_info or "{}")
    assert info.get("error_type") == ENGINE_START_FAILURE_ERROR_TYPE
    assert info.get("error_type") != "AttemptsExhausted"
    assert "runtime_session_id empty" in (info.get("message") or "")


def test_within_threshold_not_touched():
    _seed(attempts=0, seconds_ago=5)
    fixed = sns.sweep_claim_without_session_once()

    assert fixed == 0, "阈值内保留引擎启动窗口，不得判死"
    status, _attempts, started, _r = _task_row()
    assert status == "running"
    assert started, "未判死不得清空 started_at"
    assert _busy_slots() == 1, "未判死不得归还并发槽"
    assert _event_row()[0] == "running"


def test_ghost_running_without_started_at_reports_waited_from_created_at():
    _seed(attempts=0, seconds_ago=300)
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE agent_tasks SET started_at=NULL, created_at=? WHERE id='t_3353a'",
                  (_iso(300),))
        db.commit()

    fixed = sns.sweep_claim_without_session_once()

    assert fixed == 1
    status, _attempts, _started, result_text = _task_row()
    assert status == "failed"
    assert "waited" in (result_text or ""), f"ghost 行判死文案缺 waited 证据: {result_text}"


def test_terminal_task_not_touched_again():
    _seed(attempts=0, seconds_ago=300)
    sns.sweep_claim_without_session_once()
    sns.sweep_claim_without_session_once()

    status, _attempts, _started, _r = _task_row()
    assert status == "failed", "已终态任务不得被重复处理"
    assert _busy_slots() == 0, "重复回收不得重复释放槽位导致负数"
    assert _event_row()[0] == "failed"
