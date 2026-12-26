import time
from datetime import datetime, timezone

import pytest

from src.domains.runtime import event_store as es
from src.domains.runtime.engine import service as svc

REPO = "gitcode:takeoverguard/repo"
ISSUE = "#9"
SEQ = 995001


def _seed(task_status="cancelled", event_status="takeover"):
    with svc.db_lock:
        c = svc.db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id='t_guard'")
        c.execute("DELETE FROM events WHERE seq=?", (SEQ,))
        c.execute("DELETE FROM issue WHERE repo_key=?", (REPO,))
        c.execute(
            "INSERT INTO issue (user_id, repo_key, issue_number, title, status, stage, owner_agent, "
            "scene_id, assignee) VALUES (1,?,9,'守卫测试','processing','coding','coding','default','')",
            (REPO,))
        c.execute(
            "INSERT INTO events (seq, repo_key, event_type, issue_id, agent_type, status, source, title, payload) "
            "VALUES (?,?,'a2a_event',?,'coding',?,'a2a','t','{}')",
            (SEQ, REPO, ISSUE, event_status))
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, status, agent_type, skill, prompt, "
            "env_extra, cwd, event_seq, repo_key, issue_id, user_id, account, skill_files, created_at) "
            "VALUES ('t_guard','ses_g',0,?,'coding','implementation','p','{}','/tmp/g',?,?,'#9',1,'','{}',?)",
            (task_status, SEQ, REPO, datetime.now(timezone.utc).isoformat()))
        svc.db.commit()


def _status() -> str:
    with svc.db_lock:
        c = svc.db.cursor()
        c.execute("SELECT status FROM events WHERE seq=?", (SEQ,))
        return c.fetchone()[0]


@pytest.fixture(autouse=True)
def _clean():
    _seed()
    yield
    with svc.db_lock:
        c = svc.db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id='t_guard'")
        c.execute("DELETE FROM events WHERE seq=?", (SEQ,))
        c.execute("DELETE FROM issue WHERE repo_key=?", (REPO,))
        svc.db.commit()


def test_fail_task_on_cancelled_does_not_clobber_takeover():
    svc.fail_task("t_guard", "process killed (cancelled by user)")
    assert _status() == "takeover"


def test_update_event_complete_blocks_worker_overwrite_of_takeover():
    es.update_event_complete(SEQ, "failed", result="worker late report")
    assert _status() == "takeover"
    es.update_event_complete(SEQ, "completed", result="worker late report")
    assert _status() == "takeover"


def test_takeover_service_can_finalize():
    es.update_event_complete(SEQ, "completed", result="human done", allow_from_takeover=True)
    assert _status() == "completed"

    _seed(event_status="takeover", task_status="cancelled")
    es.update_event_complete(SEQ, "cancelled", result="human gave up", allow_from_takeover=True)
    assert _status() == "cancelled"


def test_list_expires_stale_active_sessions():
    from src.domains.runtime.engine import takeover as tk
    with svc.db_lock:
        c = svc.db.cursor()
        c.execute("DELETE FROM takeover_sessions WHERE id='tkos_guard_stale'")
        c.execute(
            "INSERT INTO takeover_sessions (id, active_key, task_id, event_seq, repo_key, issue_id, "
            "agent_type, user_id, username, status, token_sha256, token_expires_at, token_issued_at) "
            "VALUES ('tkos_guard_stale','t_guard', 't_guard', ?, ?, '#9', 'coding', 1, 'tester', "
            "'active', 'x', 1, 1)",
            (SEQ, REPO))
        svc.db.commit()
    try:
        assert tk.list_takeovers(REPO, "#9", status="active") == []
        with svc.db_lock:
            c = svc.db.cursor()
            c.execute("SELECT status, active_key FROM takeover_sessions WHERE id='tkos_guard_stale'")
            assert c.fetchone() == ("expired", None)
    finally:
        with svc.db_lock:
            c = svc.db.cursor()
            c.execute("DELETE FROM takeover_sessions WHERE id='tkos_guard_stale'")
            svc.db.commit()
