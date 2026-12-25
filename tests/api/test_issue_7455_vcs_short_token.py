import base64
import uuid

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import src.api.git_proxy as gp
from src.domains.mgmt import git_credential_grant as grant
from src.kernel import vcs_token_metrics as vm
from src.kernel.auth_sdk import auth_token as at
from src.kernel.session_manager import db, db_lock

_app = FastAPI()
_app.include_router(gp.router)
_client = TestClient(_app)


def _basic(token: str) -> dict[str, str]:
    raw = base64.b64encode(f"x:{token}".encode()).decode()
    return {"Authorization": "Basic " + raw}


def _cleanup(repo_key: str) -> None:
    with db_lock:
        db.execute("DELETE FROM session_api_tokens WHERE repo_key=?", (repo_key,))
        db.commit()


@pytest.fixture()
def repo_key():
    rk = f"gitcode:acme/r-{uuid.uuid4().hex[:8]}"
    yield rk
    _cleanup(rk)


def test_grant_is_task_and_repo_bound(repo_key):
    task_id = f"t-7455-{uuid.uuid4().hex[:8]}"
    token = grant.issue_git_credential(session_key=task_id, repo_key=repo_key,
                                       agent_type="coding", user_id="7")
    state = grant.inspect_git_credential(token)
    assert state["status"] == "valid"
    info = state["info"]
    assert info["task_session_key"] == task_id
    assert info["session_key"].startswith(f"gitcredential:{task_id}:")
    assert info["repo_key"] == repo_key


def test_grant_ttl_is_capped_at_fifteen_minutes(repo_key, monkeypatch):
    task_id = f"t-ttl-{uuid.uuid4().hex[:8]}"
    # Pin the clock: _now() is whole-second, so a real clock crossing a second between
    # `before` and issuance makes expires_at == before + 1 + MAX_TTL and flakes the cap
    # assertion.
    monkeypatch.setattr(grant, "_now", lambda: 1_800_000_000)
    before = grant._now()
    token = grant.issue_git_credential(session_key=task_id, repo_key=repo_key,
                                       ttl=24 * 3600)
    state = grant.inspect_git_credential(token)
    assert state["status"] == "valid"
    expires_at = state["info"]["expires_at"]
    assert expires_at <= before + grant.GIT_CREDENTIAL_MAX_TTL
    assert expires_at > before


def test_grant_expires_after_ttl_and_returns_401(repo_key, monkeypatch):
    task_id = f"t-exp-{uuid.uuid4().hex[:8]}"
    token = grant.issue_git_credential(session_key=task_id, repo_key=repo_key, ttl=600)
    real_now = grant._now
    monkeypatch.setattr(grant, "_now", lambda: real_now() + 601)
    assert grant.inspect_git_credential(token)["status"] == "expired"
    seen = {}

    def handler(request):
        seen["hit"] = True
        return httpx.Response(200, stream=httpx.ByteStream(b""))

    monkeypatch.setattr(gp, "_UPSTREAM_TRANSPORT", httpx.MockTransport(handler))
    owner, repo = repo_key.split(":", 1)[1].split("/", 1)
    r = _client.post(f"/api/git-proxy/{owner}/{repo}.git/git-receive-pack",
                     headers=_basic(token), content=b"pack")
    assert r.status_code == 401
    assert r.json()["detail"]["error_code"] == "GIT_CREDENTIAL_EXPIRED"
    assert seen == {}


def test_grant_is_revoked_immediately_when_task_ends(repo_key, monkeypatch):
    task_id = f"t-end-{uuid.uuid4().hex[:8]}"
    at.issue_session_token(session_key=task_id, repo_key=repo_key, agent_type="coding")
    token = grant.issue_git_credential(session_key=task_id, repo_key=repo_key)
    assert grant.inspect_git_credential(token)["status"] == "valid"
    assert at.revoke_session_token(task_id) is True
    assert grant.inspect_git_credential(token)["status"] == "expired"
    seen = {}
    monkeypatch.setattr(gp, "_UPSTREAM_TRANSPORT", httpx.MockTransport(
        lambda request: seen.setdefault("hit", True) or httpx.Response(200)))
    owner, repo = repo_key.split(":", 1)[1].split("/", 1)
    r = _client.get(f"/api/git-proxy/{owner}/{repo}.git/info/refs?service=git-upload-pack",
                    headers=_basic(token))
    assert r.status_code == 401
    assert r.json()["detail"]["error_code"] == "GIT_CREDENTIAL_EXPIRED"
    assert seen == {}


def test_grant_cannot_be_renewed_by_session_token_extend(repo_key):
    task_id = f"t-norenew-{uuid.uuid4().hex[:8]}"
    session_token = at.issue_session_token(session_key=task_id, repo_key=repo_key,
                                           agent_type="coding")
    del session_token
    grant_token = grant.issue_git_credential(session_key=task_id, repo_key=repo_key,
                                             agent_type="coding")
    before = grant.inspect_git_credential(grant_token)["info"]["expires_at"]
    at.extend_session_token(task_id, ttl=3600)
    after = grant.inspect_git_credential(grant_token)["info"]["expires_at"]
    assert after == before


def test_git_proxy_records_auth_failures_by_channel(repo_key, monkeypatch):
    calls = []
    monkeypatch.setattr(vm, "record_auth_failure",
                        lambda channel, status: calls.append((channel, status)))
    r = _client.get("/api/git-proxy/acme/demo.git/info/refs?service=git-upload-pack",
                    headers=_basic("tk_not-real"))
    assert r.status_code == 401
    assert ("cli_session", 401) in calls

    calls.clear()
    r = _client.get("/api/git-proxy/acme/demo.git/info/refs?service=git-upload-pack",
                    headers=_basic("gcred_not-real"))
    assert r.status_code == 401
    assert ("askpass_short", 401) in calls

    calls.clear()
    token = grant.issue_git_credential(
        session_key=f"t-7455-{uuid.uuid4().hex[:8]}", repo_key=repo_key)
    owner, repo = repo_key.split(":", 1)[1].split("/", 1)
    r = _client.post(f"/api/git-proxy/{owner}/other-{repo}.git/git-receive-pack",
                     headers=_basic(token), content=b"pack")
    assert r.status_code == 403
    assert r.json()["detail"]["error_code"] == "GIT_CREDENTIAL_REPO_MISMATCH"
    assert ("askpass_short", 403) in calls
