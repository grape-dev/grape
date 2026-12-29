"""Issue #7718：issues status get 区分历史 failed 与当前在途派发。

覆盖验收：
- 历史 failed + 当前 running 时主状态反映在途 running，同时暴露 last_failed_event；
- 返回当前事件 seq 与 as_of，重派后读数随事件刷新；
- 无在途派发时既有 failed 读数与 last_failed_event 保持可用。
"""
import os
import uuid

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from fastapi.testclient import TestClient

from src.api.main import app
from src.kernel.session_manager import db, db_lock

client = TestClient(app)

OWNER, REPO = "org", "test7718"
REPO_KEY = f"gitcode:{OWNER}/{REPO}"
ISSUE_NUMBER = 7718


def setup_module():
    from src.api.db_setup import init_database
    init_database()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO managed_repos "
            "(repo_key, repo_owner, repo_name, full_name) VALUES (?,?,?,?)",
            (REPO_KEY, OWNER, REPO, f"{OWNER}/{REPO}"))
        db.commit()


def teardown_module():
    with db_lock:
        c = db.cursor()
        for table in ("events", "agent_tasks", "issue", "managed_repos"):
            c.execute(f"DELETE FROM {table} WHERE repo_key=?", (REPO_KEY,))
        db.commit()


def _clean():
    with db_lock:
        c = db.cursor()
        for table in ("events", "agent_tasks", "issue"):
            c.execute(f"DELETE FROM {table} WHERE repo_key=?", (REPO_KEY,))
        db.commit()


def _headers():
    from src.kernel.auth_sdk.auth_token import issue_session_token
    tok = issue_session_token(
        session_key=f"i7718-{uuid.uuid4().hex}", repo_key=REPO_KEY,
        agent_type="coding", user_id=0)
    return {"Authorization": f"Bearer {tok}"}


def _seed_issue(status="failed"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, "
            "task_description, status, stage, owner_agent) VALUES (0,'',?,?,?,?,?,?,?)",
            (REPO_KEY, ISSUE_NUMBER, "issue7718", "desc", status, "coding", "coding"))
        card_id = c.lastrowid
        db.commit()
    return card_id


def _append_event(agent, status, result=""):
    from src.domains.runtime.event_store import append_event
    return append_event(
        repo_key=REPO_KEY, event_type="a2a_event", title=f"a2a: {agent}",
        issue_id=f"#{ISSUE_NUMBER}", source="a2a", agent_type=agent,
        actor="tester", summary=f"{agent} {status}", payload={},
        status=status, result=result)


def _get_status(card_id):
    r = client.get(f"/api/issues/{card_id}/status", headers=_headers())
    assert r.status_code == 200, r.text[:400]
    return r.json()


class TestIssueStatusInflightPrecedence:
    def setup_method(self):
        _clean()

    def teardown_method(self):
        _clean()

    def test_historical_failed_plus_running_reports_running_and_failed_event(self):
        card_id = _seed_issue("failed")
        failed_seq = _append_event("coding", "failed", result="boom")
        running_seq = _append_event("coding", "running")

        out = _get_status(card_id)

        assert out["status"] == "running", out
        assert out["inflight_event"]["seq"] == running_seq, out
        assert out["current_event"]["seq"] == running_seq, out
        assert out["current_event_seq"] == running_seq, out
        assert out["last_failed_event"]["seq"] == failed_seq, out
        assert out["last_failed_event"]["status"] == "failed", out
        assert out["last_failed_event"]["created_at"], out
        assert out["last_failed_event"]["completed_at"], out
        assert out["as_of"], out

    def test_redispatch_refreshes_status_and_current_event(self):
        card_id = _seed_issue("failed")
        failed_seq = _append_event("coding", "failed", result="boom")
        first_seq = _append_event("coding", "running")
        assert _get_status(card_id)["current_event_seq"] == first_seq

        from src.domains.runtime.event_store import update_event_complete
        update_event_complete(first_seq, "failed", result="attempt failed")
        after_fail = _get_status(card_id)
        assert after_fail["status"] == "failed", after_fail
        assert after_fail["inflight_event"] is None, after_fail
        assert after_fail["last_failed_event"]["seq"] == first_seq, after_fail

        redispatch_seq = _append_event("coding", "running")
        refreshed = _get_status(card_id)
        assert refreshed["status"] == "running", refreshed
        assert refreshed["current_event_seq"] == redispatch_seq, refreshed
        assert refreshed["inflight_event"]["seq"] == redispatch_seq, refreshed
        assert refreshed["last_failed_event"]["seq"] == first_seq, refreshed
        assert failed_seq < first_seq < redispatch_seq

    def test_without_inflight_keeps_failed_status_and_last_failed_event(self):
        card_id = _seed_issue("failed")
        failed_seq = _append_event("coding", "failed", result="boom")

        out = _get_status(card_id)

        assert out["status"] == "failed", out
        assert out["inflight_event"] is None, out
        assert out["current_event_seq"] == failed_seq, out
        assert out["last_failed_event"]["seq"] == failed_seq, out
        assert out["as_of"], out