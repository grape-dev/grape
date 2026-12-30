"""Issue #6633: agent reopen becomes a human approval, not a bare 403."""
import os

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_issue_6633.db"))
os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

import src.api.git_repo_api as gra
from src.api.db_setup import init_database
from src.api.main import app
from src.domains.mgmt import approvals

init_database()
_client = TestClient(app)

REPO_KEY = "gitcode:example-user/demo"
OWNER_ID = "u-owner"
ISSUE = 42

_SESSION_USER = {
    "id": "u-worker",
    "username": "worker",
    "auth_type": "session_token",
    "session_key": "task:t-6633",
    "repo_key": REPO_KEY,
    "agent_type": "vod",
}

_APPROVER = {"id": OWNER_ID, "username": "owner", "auth_type": "jwt"}


@pytest.fixture(autouse=True)
def _clean_approvals():
    approvals._ensure_table()
    db, lock = approvals._db()
    with lock:
        db.execute(f"DELETE FROM {approvals._TABLE} WHERE repo_key=?", (REPO_KEY,))
        db.commit()
    yield


def _session_override():
    app.dependency_overrides[gra.get_current_user_or_api_key] = lambda: dict(_SESSION_USER)
    app.dependency_overrides[gra._provider] = lambda: "gitcode"


def _create_request(monkeypatch):
    _session_override()
    monkeypatch.setattr(gra, "_capability_guard", lambda *a, **k: None)
    monkeypatch.setattr(gra, "_release_guard_reject", lambda *a, **k: None)
    monkeypatch.setattr(gra, "_issue_owner_user_id", lambda *a, **k: OWNER_ID)
    import src.domains.runtime.vcs.release_guard as rg

    monkeypatch.setattr(rg, "resolve_session_task_issue", lambda *a, **k: ISSUE)
    try:
        r = _client.patch(f"/api/git-repo/example-user/demo/issues/{ISSUE}",
                          json={"state": "reopen"})
    finally:
        app.dependency_overrides.clear()
    assert r.status_code == 202, r.text
    return r.json()


def test_agent_reopen_returns_pending_approval(monkeypatch):
    body = _create_request(monkeypatch)
    assert body["status"] == "pending_approval"
    assert body["request_id"] and body["approve_url"] and body["expires_at"]
    assert body["issue_number"] == ISSUE


def test_owner_approval_executes_reopen_once(monkeypatch):
    body = _create_request(monkeypatch)
    seen = []

    def _fake_vcs(provider, method, url, token=None, payload=None, *a, **k):
        seen.append((method, payload))
        if method == "GET":
            return {"title": "demo issue"}
        assert payload.get("state") == "reopen"
        return {"number": ISSUE, "state": "open"}

    monkeypatch.setattr(gra, "_repo_token", lambda *a, **k: "USER-TOKEN")
    monkeypatch.setattr(gra, "_vcs_req", _fake_vcs)
    app.dependency_overrides[gra._require_reopen_approver] = lambda: dict(_APPROVER)
    try:
        r = _client.post(f"/api/git-repo/reopen-approvals/{body['request_id']}/approve")
        assert r.status_code == 200, r.text
        assert r.json()["execution_result"] == "succeeded"
        assert r.json()["issue_state"] == "open"
        again = _client.post(f"/api/git-repo/reopen-approvals/{body['request_id']}/approve")
        assert again.status_code == 200, again.text
        assert again.json()["already_decided"] is True
    finally:
        app.dependency_overrides.clear()
    patches = [p for m, p in seen if m == "PATCH"]
    assert len(patches) == 1, "一次性消费：重复批准不得再次写上游"


def test_failed_execution_can_retry_once_claimed(monkeypatch):
    body = _create_request(monkeypatch)
    calls = {"token": 0}
    seen = []

    def _fake_token(*a, **k):
        calls["token"] += 1
        if calls["token"] == 1:
            raise HTTPException(status_code=424, detail={
                "code": 424, "error_code": "CREDENTIAL_NOT_CONFIGURED",
                "message": "first attempt missing credential"})
        return "USER-TOKEN"

    def _fake_vcs(provider, method, url, token=None, payload=None, *a, **k):
        seen.append((method, payload))
        if method == "GET":
            return {"title": "demo issue"}
        return {"number": ISSUE, "state": "open"}

    monkeypatch.setattr(gra, "_repo_token", _fake_token)
    monkeypatch.setattr(gra, "_vcs_req", _fake_vcs)
    app.dependency_overrides[gra._require_reopen_approver] = lambda: dict(_APPROVER)
    try:
        r1 = _client.post(f"/api/git-repo/reopen-approvals/{body['request_id']}/approve")
        assert r1.status_code == 424, r1.text
        assert approvals.get_request(body["request_id"])["execution_result"] == "failed"
        r2 = _client.post(f"/api/git-repo/reopen-approvals/{body['request_id']}/approve")
        assert r2.status_code == 200, r2.text
        assert r2.json()["execution_result"] == "succeeded"
        r3 = _client.post(f"/api/git-repo/reopen-approvals/{body['request_id']}/approve")
        assert r3.status_code == 200 and r3.json()["already_decided"] is True
    finally:
        app.dependency_overrides.clear()
    patches = [p for m, p in seen if m == "PATCH"]
    assert len(patches) == 1


def test_non_owner_cannot_approve(monkeypatch):
    body = _create_request(monkeypatch)
    app.dependency_overrides[gra._require_reopen_approver] = (
        lambda: {"id": "u-stranger", "username": "stranger", "auth_type": "jwt"})
    try:
        r = _client.post(f"/api/git-repo/reopen-approvals/{body['request_id']}/approve")
    finally:
        app.dependency_overrides.clear()
    assert r.status_code == 403, r.text
    assert r.json()["detail"]["error_code"] == "reopen_approve_forbidden"
    assert approvals.get_request(body["request_id"])["status"] == "pending"

def test_expired_request_is_terminal():
    rec = approvals.request(REPO_KEY, ISSUE, requester_user_id="u-worker",
                            owner_user_id=OWNER_ID)
    db, lock = approvals._db()
    with lock:
        db.execute(f"UPDATE {approvals._TABLE} SET expires_at=? WHERE request_id=?",
                   (approvals._now() - 1, rec["request_id"]))
        db.commit()
    with pytest.raises(approvals.ReopenApprovalError) as ei:
        approvals.decide(rec["request_id"], OWNER_ID, True)
    assert ei.value.status == 410
    assert ei.value.extra.get("approved") is False


def test_request_rate_limit_after_decision():
    rec = approvals.request(REPO_KEY, ISSUE, requester_user_id="u-worker",
                            owner_user_id=OWNER_ID)
    approvals.decide(rec["request_id"], OWNER_ID, False)
    with pytest.raises(approvals.ReopenApprovalError) as ei:
        approvals.request(REPO_KEY, ISSUE, requester_user_id="u-worker",
                          owner_user_id=OWNER_ID)
    assert ei.value.status == 429
    assert ei.value.code == "reopen_rate_limited"
