"""Issue #4430：git-credential 的 one-shot / TTL 契约。

背景（真机复验）：`GET /api/repos/{owner}/{repo}/git-credential` 自称
「One-shot / short-lived」，但响应里的 `expires_in=600` 只是字段声明——
换券后 +631.8s 复用同一张券 push 仍成功、同一会话连续换券返回同一值。

修复口径（见 Issue Expected behavior 3，允许受限降级）：
- 默认路径**如实描述**：返回的是上游平台 token，`expires_in` 只是客户端刷新
  提示，不是被强制执行的 TTL（响应字段 `one_shot=false` / `ttl_enforced=false`）；
- `one_shot=true`：本服务签发 `gcred_` 一次性券，每次换券都是新值；券只在
  `/api/git-proxy` 兑换上游 token，代理在**鉴权层**校验 TTL 与仓库绑定——
  超时券在到达上游前被 401 拒绝，不产生远端写入。

本组用例覆盖：新值、过期拒绝且零上游调用、仓库绑定、TTL 内正常转发、
以及默认/一次性两种响应契约的自述字段。
"""
from __future__ import annotations

import base64
import hashlib
import uuid

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import src.api.git_proxy as gp
from src.domains.mgmt import git_credential_grant as grant
from src.domains.mgmt.routes import repos as mrepos
from src.kernel.session_manager import db, db_lock

_app = FastAPI()
_app.include_router(gp.router)
_client = TestClient(_app)


def _sha(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _basic(token: str) -> dict[str, str]:
    raw = base64.b64encode(f"x:{token}".encode()).decode()
    return {"Authorization": "Basic " + raw}


def _cleanup(repo_key: str) -> None:
    with db_lock:
        db.execute(
            "DELETE FROM session_api_tokens WHERE repo_key=? AND kind=?",
            (repo_key, grant.GIT_CREDENTIAL_KIND),
        )
        db.commit()


@pytest.fixture()
def repo_key():
    rk = f"gitcode:acme/r-{uuid.uuid4().hex[:8]}"
    yield rk
    _cleanup(rk)


# ---------------------------------------------------------------- 券的签发/校验
def test_each_issue_returns_a_new_value(repo_key):
    a = grant.issue_git_credential(session_key="t-one", repo_key=repo_key,
                                   agent_type="coding", user_id="7")
    b = grant.issue_git_credential(session_key="t-one", repo_key=repo_key,
                                   agent_type="coding", user_id="7")
    assert a != b
    assert _sha(a) != _sha(b)
    assert a.startswith(grant.GIT_CREDENTIAL_PREFIX)
    assert grant.inspect_git_credential(a)["status"] == "valid"
    assert grant.inspect_git_credential(b)["status"] == "valid"


def test_expired_grant_is_rejected(repo_key, monkeypatch):
    token = grant.issue_git_credential(session_key="t-two", repo_key=repo_key, ttl=600)
    real_now = grant._now
    monkeypatch.setattr(grant, "_now", lambda: real_now() + grant.GIT_CREDENTIAL_TTL + 1)
    state = grant.inspect_git_credential(token)
    assert state["status"] == "expired"


def test_grant_is_bound_to_its_repo(repo_key):
    token = grant.issue_git_credential(session_key="t-three", repo_key=repo_key)
    assert grant.verify_git_credential_for_repo(token, repo_key)["status"] == "valid"
    other = grant.verify_git_credential_for_repo(token, "gitcode:acme/another")
    assert other["status"] == "repo_mismatch"


def test_unknown_grant_is_rejected():
    assert grant.inspect_git_credential("gcred_not-a-real-grant")["status"] == "unknown"
    assert grant.inspect_git_credential("tk_not-a-grant")["status"] == "not_grant"
    assert grant.inspect_git_credential("")["status"] == "missing"


# ---------------------------------------------------------------- 代理鉴权层
def _patch_upstream(monkeypatch, seen: dict):
    def handler(request: httpx.Request) -> httpx.Response:
        seen["auth"] = request.headers.get("authorization", "")
        seen["path"] = request.url.path
        return httpx.Response(200, stream=httpx.ByteStream(b"001e# service=git-upload-pack\n0000"))

    monkeypatch.setattr(gp, "_repo_token", lambda *a, **k: "BOT_PAT")
    monkeypatch.setattr(gp, "clone_url", lambda repo_key: "https://up.example/acme/demo.git")
    monkeypatch.setattr(gp, "clone_auth_header", lambda repo_key, token: f"Basic {token}")
    monkeypatch.setattr(gp, "_UPSTREAM_TRANSPORT", httpx.MockTransport(handler))


def test_valid_grant_forwards_with_upstream_token(repo_key, monkeypatch):
    token = grant.issue_git_credential(session_key="t-four", repo_key=repo_key,
                                       agent_type="coding", user_id="7")
    seen: dict = {}
    _patch_upstream(monkeypatch, seen)
    owner, repo = repo_key.split(":", 1)[1].split("/", 1)
    r = _client.get(f"/api/git-proxy/{owner}/{repo}.git/info/refs?service=git-upload-pack",
                    headers=_basic(token))
    assert r.status_code == 200, r.text
    assert seen["auth"] == "Basic BOT_PAT"
    assert token not in seen["auth"]


def test_expired_grant_never_reaches_upstream(repo_key, monkeypatch):
    token = grant.issue_git_credential(session_key="t-five", repo_key=repo_key)
    seen: dict = {}
    _patch_upstream(monkeypatch, seen)
    real_now = grant._now
    monkeypatch.setattr(grant, "_now", lambda: real_now() + grant.GIT_CREDENTIAL_TTL + 1)
    owner, repo = repo_key.split(":", 1)[1].split("/", 1)
    r = _client.post(f"/api/git-proxy/{owner}/{repo}.git/git-receive-pack",
                     headers=_basic(token), content=b"pack")
    assert r.status_code == 401, r.text
    assert r.json()["detail"]["error_code"] == "GIT_CREDENTIAL_EXPIRED"
    assert seen == {}


def test_grant_for_other_repo_is_rejected(repo_key, monkeypatch):
    token = grant.issue_git_credential(session_key="t-six", repo_key=repo_key)
    seen: dict = {}
    _patch_upstream(monkeypatch, seen)
    owner, _repo = repo_key.split(":", 1)[1].split("/", 1)
    r = _client.get(f"/api/git-proxy/{owner}/some-other-repo.git/info/refs?service=git-upload-pack",
                    headers=_basic(token))
    assert r.status_code == 403, r.text
    assert r.json()["detail"]["error_code"] == "GIT_CREDENTIAL_REPO_MISMATCH"
    assert seen == {}


# ---------------------------------------------------------------- 端点契约
def _patch_credential_resolution(monkeypatch):
    import src.domains.runtime.vcs.clone_identity as ci

    monkeypatch.setattr(ci, "_fetch_login", lambda p, t: "token-login")
    monkeypatch.setattr(mrepos, "_repo_platform_token",
                        lambda owner, repo, user, p, **kw: ("fake-token", "user"))


def test_default_mode_contract_is_truthful(monkeypatch):
    """默认路径返回上游 token：必须自述 one_shot=False / ttl_enforced=False。"""
    _patch_credential_resolution(monkeypatch)
    cred = mrepos.get_repo_git_credential("foo", "bar", user={"id": 0}, p="gitee",
                                          one_shot=False)
    assert cred["password"] == "fake-token"
    assert cred["expires_in"] == mrepos._CREDENTIAL_TTL
    assert cred["one_shot"] is False
    assert cred["ttl_enforced"] is False
    assert cred["auth_mode"] == "direct_upstream"


def test_one_shot_mode_issues_fresh_proxy_grant(monkeypatch):
    _patch_credential_resolution(monkeypatch)
    monkeypatch.setenv("GRAPE_GIT_PROXY_BASE", "https://grape.example.com")
    rk = "gitee:foo/bar"
    _cleanup(rk)
    try:
        user = {"id": "7", "session_key": "t-endpoint", "agent_type": "coding",
                "auth_type": "session_token", "repo_key": rk}
        first = mrepos.get_repo_git_credential("foo", "bar", user=dict(user), p="gitee",
                                               one_shot=True)
        second = mrepos.get_repo_git_credential("foo", "bar", user=dict(user), p="gitee",
                                                one_shot=True)
        assert first["password"] != second["password"]
        assert first["password"].startswith(grant.GIT_CREDENTIAL_PREFIX)
        assert first["auth_mode"] == "git_proxy"
        assert first["one_shot"] is True
        assert first["ttl_enforced"] is True
        assert first["expires_in"] == mrepos._CREDENTIAL_TTL
        assert "/api/git-proxy/foo/bar.git" in first["clone_url"]
        assert grant.verify_git_credential_for_repo(first["password"], rk)["status"] == "valid"
    finally:
        _cleanup(rk)


def test_one_shot_without_proxy_fails_closed(monkeypatch):
    from fastapi import HTTPException

    _patch_credential_resolution(monkeypatch)
    monkeypatch.delenv("GRAPE_GIT_PROXY_BASE", raising=False)
    user = {"id": "7", "session_key": "t-endpoint-2", "agent_type": "coding",
            "auth_type": "session_token"}
    with pytest.raises(HTTPException) as ei:
        mrepos.get_repo_git_credential("foo", "bar", user=user, p="gitee", one_shot=True)
    assert ei.value.status_code == 503
    assert ei.value.detail["error_code"] == "GIT_PROXY_NOT_CONFIGURED"


def test_one_shot_requires_session_identity(monkeypatch):
    from fastapi import HTTPException

    _patch_credential_resolution(monkeypatch)
    monkeypatch.setenv("GRAPE_GIT_PROXY_BASE", "https://grape.example.com")
    with pytest.raises(HTTPException) as ei:
        mrepos.get_repo_git_credential("foo", "bar", user={"id": 0}, p="gitee", one_shot=True)
    assert ei.value.status_code == 400
    assert ei.value.detail["error_code"] == "ONE_SHOT_REQUIRES_SESSION"