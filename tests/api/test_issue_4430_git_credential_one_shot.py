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


def test_enforce_linked_repo_push_via_one_shot_grant_is_denied(repo_key, monkeypatch):
    """A9：一次性券 push 与 tk_ push 同口径——关联仓的代码写通道必须 403。

    会话仓 A、场景关联仓 B（=repo_key）。券按 B 签发，代理必须还原原会话仓 A 再做
    作用域判定，命中 ``capability_not_allowed_for_linked_repo``。修复前券的
    ``user["repo_key"]`` 取券绑定仓 B，与目标相等即放行，请求会到达上游。
    """
    from src.api import session_repo_scope as srs
    from src.kernel.auth_sdk import auth_token as at

    session_key = f"t-a9-{uuid.uuid4().hex[:8]}"
    session_repo = f"gitcode:acme/session-{uuid.uuid4().hex[:8]}"
    linked_repo = repo_key
    at.issue_session_token(session_key=session_key, repo_key=session_repo,
                           agent_type="coding", user_id="7")
    monkeypatch.setattr(srs, "_issue_id_for_session", lambda _k: "#7")
    monkeypatch.setattr(srs, "_scene_id_for", lambda _rk, _i: "scene-a9")
    monkeypatch.setattr(srs, "_linked_repo_keys", lambda _s, _rk: [linked_repo])
    srs.reset_scope_cache()
    monkeypatch.setenv(srs.ENV_MODE, srs.MODE_ENFORCE)
    token = grant.issue_git_credential(session_key=session_key, repo_key=linked_repo,
                                       agent_type="coding", user_id="7")
    seen: dict = {}
    _patch_upstream(monkeypatch, seen)
    owner, repo = linked_repo.split(":", 1)[1].split("/", 1)
    try:
        r = _client.post(f"/api/git-proxy/{owner}/{repo}.git/git-receive-pack",
                         headers=_basic(token), content=b"pack")
        assert r.status_code == 403, r.text
        detail = r.json()["detail"]
        assert detail["error_code"] == srs.ERROR_CODE
        assert detail["reason"] == srs.REASON_CAPABILITY_NOT_ALLOWED
        assert detail["session_repo"] == session_repo
        assert detail["target_repo"] == linked_repo
        assert seen == {}, "关联仓 push 不得到达上游"
    finally:
        srs.reset_scope_cache()
        at.revoke_session_token_immediate(session_key)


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


def test_one_shot_not_applicable_for_criteria_repo(monkeypatch):
    """受控判据仓（用户 API Key）不支持代理券：400，且在解析上游 token 之前判定。

    Issue #4430 review 建议项：one_shot 前置判定若不早于 `_repo_platform_token`，
    这类请求会先解析 PAT / 做 bot 探测，失效 bot 仓将返回 401 而非本错误码。
    """
    from fastapi import HTTPException

    _patch_credential_resolution(monkeypatch)
    monkeypatch.setenv("GRAPE_GIT_PROXY_BASE", "https://grape.example.com")
    called: list = []
    monkeypatch.setattr(mrepos, "_repo_platform_token",
                        lambda *a, **k: called.append(1) or ("fake-token", "criteria_user"))
    with pytest.raises(HTTPException) as ei:
        mrepos.get_repo_git_credential(
            "foo", "bar", user={"id": 9, "auth_type": "api_key"}, p="gitee", one_shot=True)
    assert ei.value.status_code == 400
    assert ei.value.detail["error_code"] == "ONE_SHOT_NOT_APPLICABLE"
    assert called == [], "one_shot 前置判定必须早于上游 token 解析"


def test_one_shot_issue_failure_returns_503(monkeypatch):
    """券签发失败必须显式 503，不得退回长期上游 PAT。"""
    from fastapi import HTTPException

    _patch_credential_resolution(monkeypatch)
    monkeypatch.setenv("GRAPE_GIT_PROXY_BASE", "https://grape.example.com")
    monkeypatch.setattr(grant, "issue_git_credential",
                        lambda **kw: (_ for _ in ()).throw(RuntimeError("db down")))
    user = {"id": "7", "session_key": "t-issue-fail", "agent_type": "coding",
            "auth_type": "session_token"}
    with pytest.raises(HTTPException) as ei:
        mrepos.get_repo_git_credential("foo", "bar", user=user, p="gitee", one_shot=True)
    assert ei.value.status_code == 503
    assert ei.value.detail["error_code"] == "GIT_CREDENTIAL_ISSUE_FAILED"


def test_grant_identity_reaches_upstream_token_resolver(repo_key, monkeypatch):
    """代理用 grant 落库身份调 `_repo_token` 现解析上游 token（不是常量替身）。"""
    token = grant.issue_git_credential(session_key="t-ident", repo_key=repo_key,
                                       agent_type="coding", user_id="7")
    seen: dict = {}
    _patch_upstream(monkeypatch, seen)

    def spy(owner, repo, user, provider):
        seen["user"] = dict(user)
        seen["provider"] = provider
        return "BOT_PAT"

    monkeypatch.setattr(gp, "_repo_token", spy)
    owner, repo = repo_key.split(":", 1)[1].split("/", 1)
    r = _client.get(f"/api/git-proxy/{owner}/{repo}.git/info/refs?service=git-upload-pack",
                    headers=_basic(token))
    assert r.status_code == 200, r.text
    assert seen["user"]["session_key"] == "t-ident"   # 已从 gitcredential: 命名空间取回原会话键
    assert seen["user"]["agent_type"] == "coding"
    assert seen["user"]["repo_key"] == repo_key


def test_grant_session_key_with_colons_preserves_original_key(repo_key, monkeypatch):
    """CS2-01：原会话键本身含冒号（conv:<id>）时不能被截断。

    券命名空间形如 ``gitcredential:<原会话键>:<随机>``；按 split(":", 2)[1]
    解析会把 ``conv:<id>`` 截成 ``conv``，导致 scene 关联仓判定落空并静默回落到
    券绑定仓（A9 fail-open），审计里的 session_key 也会记错。
    """
    from src.api import git_proxy as gp

    token = grant.issue_git_credential(
        session_key="conv:abc-123", repo_key=repo_key,
        agent_type="chat", user_id=7,
    )
    info = grant.inspect_git_credential(token)["info"]
    assert info["session_key"].startswith("gitcredential:conv:abc-123:")
    assert info["task_session_key"] == "conv:abc-123"

    monkeypatch.setattr(gp, "session_repo_for_grant", lambda _k: "")
    user = gp._grant_user(info)
    assert user["session_key"] == "conv:abc-123"
    assert user["repo_key"] == repo_key


def test_terminal_revoke_invalidates_grant_before_ttl(repo_key, monkeypatch):
    """任务终态吊销（精确 session_key）必须同时作废该会话签发的券。

    Issue #4430 review Required：券行在 `gitcredential:<会话键>:<随机>` 命名空间，
    只按精确 session_key 缩短有效期命中不了；修复前任务结束后券仍可用 ≤600s。
    """
    from src.kernel.auth_sdk import auth_token

    token = grant.issue_git_credential(session_key="t-revoke", repo_key=repo_key,
                                       agent_type="coding", user_id="7")
    assert grant.inspect_git_credential(token)["status"] == "valid"
    auth_token.revoke_session_token("t-revoke")
    assert grant.inspect_git_credential(token)["status"] == "expired"

    seen: dict = {}
    _patch_upstream(monkeypatch, seen)
    owner, repo = repo_key.split(":", 1)[1].split("/", 1)
    r = _client.post(f"/api/git-proxy/{owner}/{repo}.git/git-receive-pack",
                     headers=_basic(token), content=b"pack")
    assert r.status_code == 401, r.text
    assert r.json()["detail"]["error_code"] == "GIT_CREDENTIAL_EXPIRED"
    assert seen == {}, "已吊销的券不得到达上游"