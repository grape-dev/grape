"""Issue #4933：report_missing 级联取消 → 重派/自报可自动恢复全链路回归。

覆盖验收标准：
- 系统补偿级联取消的任务带 ``resume-from-cascade`` 标记，且不即时撤销 tk_；
- 重派/自报时把 cancelled 任务纠正为可执行态并**强制换发新 session token**；
- 用户主动取消（无标记）不被自动复活；
- Issue 已 cancelled 但上游真实交付已落盘时，a2a/自报判定为可恢复；
- 同 worker 关联链（同一 issue_session_id）的跨单写入获得隐式授权。
"""
import json
import os
import uuid

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ["DEVOPS_DB_PATH"] = os.path.join(ROOT, "data", "test_issue_4933.db")
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"

import pytest
from fastapi.testclient import TestClient

from src.kernel.auth_sdk import auth_token
from src.api.main import app
from src.api.db_setup import init_database
from src.kernel.auth_sdk.auth_token import verify_session_token
from src.kernel.session_manager import db, db_lock

init_database()

REPO = "gitcode:issue4933/r"
_client = TestClient(app)


def _seed_runtime_session(agent="coding"):
    with db_lock:
        c = db.cursor()
        sid = f"i4933sess-{agent}-{uuid.uuid4().hex[:6]}"
        c.execute(
            "INSERT OR REPLACE INTO devops_agent_session (id, repo_key, agent_type, status) "
            "VALUES (?,?,?,'idle')", (sid, REPO, agent))
        name = "i4933rt-" + uuid.uuid4().hex[:6]
        c.execute(
            "INSERT INTO agent_runtimes (name, display_name, credential_id, installed, "
            "healthy, status, scope, owner_id) "
            "VALUES (?,?,'0',1,1,'online','global','')", (name, name))
        rid = c.lastrowid
        db.commit()
    return sid, rid


def _enqueue(agent="coding"):
    from src.domains.runtime.engine.service import enqueue_task
    sid, rid = _seed_runtime_session(agent)
    tid = enqueue_task(agent_session_id=sid, runtime_id=rid, prompt="p", cwd=".",
                       repo_key=REPO, agent_type=agent, env_extra={})
    with db_lock:
        row = db.cursor().execute(
            "SELECT env_extra FROM agent_tasks WHERE id=?", (tid,)).fetchone()
    from src.domains.runtime.engine.env_extra_security import decrypt_env_extra
    return tid, decrypt_env_extra(row[0])["GRAPE_SESSION_TOKEN"]


def _status(tid):
    with db_lock:
        row = db.cursor().execute("SELECT status FROM agent_tasks WHERE id=?", (tid,)).fetchone()
        return row[0] if row else ""


def _errors(tid):
    with db_lock:
        row = db.cursor().execute("SELECT errors FROM agent_tasks WHERE id=?", (tid,)).fetchone()
    return json.loads(row[0] or "[]")


def _set_status(tid, status):
    with db_lock:
        db.cursor().execute("UPDATE agent_tasks SET status=? WHERE id=?", (status, tid))
        db.commit()


def _seed_event(status="running", cascade_reason=""):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (repo_key, issue_id, event_type, agent_type, status, "
            "result, cascade_reason) VALUES (?,?,?,?,?,?,?)",
            (REPO, "#4933", "a2a_event", "coding", status, "", cascade_reason))
        seq = c.lastrowid
        db.commit()
    return seq


def _link_event(tid, seq):
    with db_lock:
        db.cursor().execute(
            "UPDATE agent_tasks SET event_seq=? WHERE id=?", (seq, tid))
        db.commit()


@pytest.fixture(autouse=True)
def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE repo_key=?", (REPO,))
        c.execute("DELETE FROM events WHERE repo_key=?", (REPO,))
        c.execute("DELETE FROM issue WHERE repo_key=?", (REPO,))
        c.execute("DELETE FROM devops_agent_session WHERE repo_key=?", (REPO,))
        c.execute("DELETE FROM session_api_tokens WHERE repo_key=?", (REPO,))
        db.commit()
    yield


def test_cascade_cancel_marks_marker_and_keeps_token():
    from src.domains.runtime.engine.service import update_task_status
    tid, old_tok = _enqueue()
    seq = _seed_event(status="running")
    _link_event(tid, seq)
    with db_lock:
        db.cursor().execute("UPDATE agent_tasks SET status='running' WHERE id=?", (tid,))
        db.commit()
    update_task_status(tid, "cancelled", cascade_trigger="sweeper")
    assert _status(tid) == "cancelled"
    assert any(e.get("error_code") == "CASCADE_RESUME_AVAILABLE" for e in _errors(tid))
    # 级联取消不是用户主动收敛，tk_ 不即时撤销，retry 进程仍可自报
    assert verify_session_token(old_tok) is not None


def test_sweeper_user_termination_is_not_marked_resumable():
    """Issue #4933 复审回归：反向回收的「用户终止」不得被写成可复活标记。"""
    from src.domains.runtime.engine.service import update_task_status
    tid, _ = _enqueue()
    seq = _seed_event(status="running")
    _link_event(tid, seq)
    with db_lock:
        db.cursor().execute("UPDATE agent_tasks SET status='running' WHERE id=?", (tid,))
        db.commit()
    # 即使事件被级联成 report_missing 文案，cancel_origin=user 仍禁止写标记
    update_task_status(tid, "cancelled", cascade_trigger="sweeper", cancel_origin="user")
    assert _status(tid) == "cancelled"
    assert not any(e.get("error_code") == "CASCADE_RESUME_AVAILABLE" for e in _errors(tid))


def test_redispatch_marker_only_from_marked_cancelled_task():
    """Issue #4933 复审回归：仅带标记的旧任务才向重派新任务传播标记。"""
    from src.domains.runtime.engine import cascade_resume as cr
    tid, _ = _enqueue()
    _set_status(tid, "cancelled")
    assert cr.task_has_resume_marker_by_id(tid) is False, "用户取消无标记，不得传播"
    assert cr.mark_resume_from_cascade(tid, trigger="sweeper") is True
    assert cr.task_has_resume_marker_by_id(tid) is True


def test_revive_and_reissue_rotates_token():
    from src.domains.runtime.engine import cascade_resume as cr
    tid, old_tok = _enqueue()
    _set_status(tid, "cancelled")
    assert cr.mark_resume_from_cascade(tid, trigger="sweeper") is True
    res = cr.revive_and_reissue(tid)
    assert res["ok"] is True and res["token_reissued"] is True
    assert res["status"] == "queued"
    assert _status(tid) == "queued"
    with db_lock:
        row = db.cursor().execute(
            "SELECT env_extra FROM agent_tasks WHERE id=?", (tid,)).fetchone()
    from src.domains.runtime.engine.env_extra_security import decrypt_env_extra
    new_tok = decrypt_env_extra(row[0])["GRAPE_SESSION_TOKEN"]
    assert new_tok and new_tok != old_tok
    assert verify_session_token(new_tok) is not None
    assert verify_session_token(old_tok) is None, "旧 tk_ 必须被轮换作废"


def test_revive_rejects_user_cancel_without_marker():
    from src.domains.runtime.engine import cascade_resume as cr
    tid, _ = _enqueue()
    _set_status(tid, "cancelled")
    res = cr.revive_and_reissue(tid)
    assert res["ok"] is False
    assert _status(tid) == "cancelled", "用户主动取消（无标记）不得被自动复活"


def test_upstream_delivered_and_issue_recoverable():
    from src.domains.runtime.engine import cascade_resume as cr
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, status) "
            "VALUES (?,?,?,?,?,'cancelled')", (0, "selftest", REPO, 4933, "cascade"))
        c.execute(
            "INSERT INTO events (repo_key, issue_id, event_type, agent_type, status, "
            "result, cascade_reason) VALUES (?,?,?,?,?,?,?)",
            (REPO, "#4933", "a2a_event", "coding", "cancelled", "真实结论",
             "report_missing_backfilled"))
        db.commit()
    assert cr.upstream_delivered(REPO, 4933) is True
    assert cr.issue_cancelled_recoverable(REPO, 4933) is True


def test_issue_cancelled_not_recoverable_without_delivery():
    from src.domains.runtime.engine import cascade_resume as cr
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, status) "
            "VALUES (?,?,?,?,?,'cancelled')", (0, "selftest", REPO, 4934, "user cancel"))
        db.commit()
    assert cr.upstream_delivered(REPO, 4934) is False
    assert cr.issue_cancelled_recoverable(REPO, 4934) is False


def test_self_complete_recovers_cancelled_with_marker():
    from src.domains.runtime.engine import cascade_resume as cr
    tid, old_tok = _enqueue()
    _set_status(tid, "cancelled")
    cr.mark_resume_from_cascade(tid, trigger="sweeper")
    r = _client.post("/api/tasks/complete", json={"result_text": "已交付"},
                     headers={"Authorization": f"Bearer {old_tok}"})
    assert r.status_code == 200
    assert r.json().get("recoverable_from_cascade") is not False
    assert _status(tid) != "cancelled"


def test_self_complete_user_cancel_stays_terminal():
    tid, tok = _enqueue()
    _set_status(tid, "cancelled")
    r = _client.post("/api/tasks/complete", json={"result_text": "x"},
                     headers={"Authorization": f"Bearer {tok}"})
    assert r.status_code == 200
    body = r.json()
    assert body.get("already") is True and body.get("status") == "cancelled"
    assert _status(tid) == "cancelled"


def test_chain_authorization_same_issue_session():
    from src.domains.runtime.vcs.release_guard import chain_authorized
    chain = "chain-" + uuid.uuid4().hex[:6]
    t1 = "t_" + uuid.uuid4().hex[:10]
    t2 = "t_" + uuid.uuid4().hex[:10]
    with db_lock:
        c = db.cursor()
        for tid, num in ((t1, "1"), (t2, "2")):
            c.execute(
                "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, issue_id, "
                "repo_key, agent_type, prompt, status, issue_session_id) "
                "VALUES (?, 'sess', 1, ?, ?, 'coding', 'p', 'running', ?)",
                (tid, f"#{num}", REPO, chain))
        db.commit()
    assert chain_authorized(session_key=t1, task_issue=1, target_issue=2,
                            repo_key=REPO) is True
    assert chain_authorized(session_key=t1, task_issue=1, target_issue=3,
                            repo_key=REPO) is False