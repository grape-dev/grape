"""B′：coding 接管 review 只能创建 pending approval；用户批准后才执行。"""
from __future__ import annotations

import os
import sys
import time

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ["DEVOPS_DB_PATH"] = os.path.join(ROOT, "data", "test_review_approvals.db")
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"

from fastapi.testclient import TestClient

import src.api.main as main_mod
from src.api.db_setup import init_database
from src.api.deps import get_current_user_or_api_key, require_no_session_token
from src.domains.runtime import review_approvals as ra
from src.domains.runtime.routes import issues as issues_mod
from src.kernel.session_manager import db, db_lock

init_database()
app = main_mod.app
_client = TestClient(app)

REPO = "gitcode:bprime/demo"
TASK = "t_bprime_1"
ISSUE_NUM = "4361"


def _seed():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue_review_approvals WHERE repo_key=?", (REPO,))
        c.execute("DELETE FROM takeover_sessions WHERE repo_key=?", (REPO,))
        c.execute("DELETE FROM issue WHERE repo_key=?", (REPO,))
        c.execute("INSERT INTO issue (user_id, repo_key, issue_number, title, status, stage,"
                  " owner_agent, scene_id, assignee) VALUES (?,?,?,?,?,?,?,?,?)",
                  (1, REPO, ISSUE_NUM, "B′", "pending_review", "coding", "coding", "default", ""))
        c.execute("INSERT INTO takeover_sessions (id, task_id, repo_key, issue_id, agent_type,"
                  " user_id, status) VALUES (?,?,?,?,?,?,?)",
                  ("tkos_bp", TASK, REPO, f"#{ISSUE_NUM}", "coding", "1", "active"))
        db.commit()
    ra.ensure_table()


def _issue_id() -> int:
    with db_lock:
        c = db.cursor()
        c.execute("SELECT id FROM issue WHERE repo_key=? AND issue_number=?", (REPO, ISSUE_NUM))
        return int(c.fetchone()[0])


_TKO = {"id": 1, "username": "u", "auth_type": "takeover",
        "session_key": f"takeover:{TASK}", "repo_key": REPO, "agent_type": "coding"}
_USER = {"id": 1, "username": "u", "auth_type": "jwt", "token_type": "jwt"}


def _as_agent():
    app.dependency_overrides[get_current_user_or_api_key] = lambda: dict(_TKO)


def _as_user():
    app.dependency_overrides[require_no_session_token] = lambda: dict(_USER)


def test_coding_review_pass_creates_pending_and_does_not_change_status(monkeypatch):
    _seed()
    _as_agent()
    called = []
    monkeypatch.setattr(issues_mod, "_review_pass", lambda *a, **k: called.append(a) or "passed")
    try:
        r = _client.post(f"/api/issues/{_issue_id()}/review-pass", json={"target": "processing"})
    finally:
        app.dependency_overrides.clear()
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["pending_approval"] is True, body
    assert body["approval_id"]
    assert not called, "coding tko_ 不得直接执行 review-pass"
    with db_lock:
        c = db.cursor()
        c.execute("SELECT status FROM issue WHERE repo_key=? AND issue_number=?", (REPO, ISSUE_NUM))
        assert c.fetchone()[0] == "pending_review"


def test_user_approval_executes_review_pass(monkeypatch):
    _seed()
    _as_agent()
    r = _client.post(f"/api/issues/{_issue_id()}/review-request", json={"target": "processing"})
    assert r.status_code == 200, r.text
    aid = r.json()["approval_id"]
    app.dependency_overrides.clear()

    called = []
    monkeypatch.setattr(issues_mod, "_review_pass", lambda *a, **k: called.append(a) or "passed_processing")
    _as_user()
    try:
        r = _client.post(f"/api/issues/{_issue_id()}/review-approvals/{aid}/approve", json={})
    finally:
        app.dependency_overrides.clear()
    assert r.status_code == 200, r.text
    assert called, "用户批准后必须真正执行 review-pass"
    assert ra.get(aid)["status"] == "approved"


def test_expired_approval_returns_410():
    _seed()
    _as_agent()
    r = _client.post(f"/api/issues/{_issue_id()}/review-request", json={"target": "processing"})
    aid = r.json()["approval_id"]
    app.dependency_overrides.clear()
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE issue_review_approvals SET expires_at=? WHERE id=?",
                  (int(time.time()) - 1, aid))
        db.commit()
    _as_user()
    try:
        r = _client.post(f"/api/issues/{_issue_id()}/review-approvals/{aid}/approve", json={})
    finally:
        app.dependency_overrides.clear()
    assert r.status_code == 410, r.text
    assert ra.get(aid)["status"] == "expired"


def test_review_request_rejects_done():
    _seed()
    _as_agent()
    try:
        r = _client.post(f"/api/issues/{_issue_id()}/review-request", json={"target": "done"})
    finally:
        app.dependency_overrides.clear()
    assert r.status_code == 400
    assert r.json()["detail"]["reason"] == "agent_finalize_forbidden"