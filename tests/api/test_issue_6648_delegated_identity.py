"""Issue #6648：代执行打标/设负责人必须绑定机器人身份，禁止串号到成员账号。

缺陷：平台 agent 解析机器人凭据偶发失败（缓存过期/轮换窗口/解析链路抖动）时，
凭据层跨身份回退到成员个人 token，打标/指派写回被记录成成员账号。本用例锁定：

- 代执行解析（``identity="bot"``）机器人不可用时失败关闭，不再回退到成员 token；
- 代执行解析在连续多次调用 / 凭据轮换后恒返回机器人身份；
- 打标与设负责人两条写回路径都按 ``identity="bot"`` 取凭据；
- 写回前身份守卫拒绝 ``user`` 来源的凭据，并且不触达上游写请求。
"""
from __future__ import annotations

import pytest
from fastapi import HTTPException

import src.api.git_repo_api as api

_P = "gitcode"
_AGENT = {"auth_type": "session_token", "id": 7, "username": "bob",
          "agent_type": "coding", "session_key": "task:6648",
          "repo_key": "gitcode:acme/demo"}


def _wire_resolver(monkeypatch, bot_token):
    """接好 ``_repo_token`` 的机器人/用户两条解析，bot_token 为可调用（模拟缓存/轮换）。"""
    monkeypatch.setattr(api, "_repo_token_identity",
                        lambda provider, owner, repo: (
                            owner, f"{provider}:{owner}/{repo}", f"{provider}:{owner}/{repo}"))
    monkeypatch.setattr(api, "check_session_repo_scope", lambda *a, **k: None)
    monkeypatch.setattr(api, "_audit_bot_credential", lambda *a, **k: None)
    monkeypatch.setattr(api, "_bot_fallback_enabled", lambda: True)
    monkeypatch.setattr(api, "_classify_credential_failure",
                        lambda provider, rk, source, errs: {
                            "code": 424, "error_code": "CREDENTIAL_NOT_CONFIGURED",
                            "provider": provider, "repo_key": rk,
                            "stage": "not_configured"})

    def _mod():
        return api._provider_module(_P)

    import src.kernel.token_service as ts
    monkeypatch.setattr(ts, "get_bot_identity_token", lambda rk: bot_token())
    monkeypatch.setattr(_mod(), "bot_token", lambda rk: "")
    monkeypatch.setattr(_mod(), "user_token", lambda username, uid: "USER_PAT")


def test_delegated_write_fails_closed_when_bot_unavailable(monkeypatch):
    _wire_resolver(monkeypatch, lambda: "")
    with pytest.raises(HTTPException) as exc:
        api._repo_token("acme", "demo", _AGENT, _P, identity="bot")
    assert exc.value.status_code == 424
    assert exc.value.detail["error_code"] == "CREDENTIAL_NOT_CONFIGURED"


def test_non_delegated_resolution_still_falls_back_to_user(monkeypatch):
    """非代执行路径（读/普通写）的既有 user 回退不受影响（零回归）。"""
    _wire_resolver(monkeypatch, lambda: "")
    assert api._repo_token("acme", "demo", _AGENT, _P) == "USER_PAT"


def test_delegated_write_never_uses_execution_chain_fallback(monkeypatch):
    """路径 B：回帖身份链为空时执行链 ``mod.bot_token(rk)`` 会落到归属者 PAT。

    ``identity="bot"`` 必须失败关闭，绝不能拿该 PAT 以成员账号写回。
    """
    _wire_resolver(monkeypatch, lambda: "")
    monkeypatch.setattr(api._provider_module(_P), "bot_token", lambda rk: "HOST_PAT")
    with pytest.raises(HTTPException) as exc:
        api._repo_token("acme", "demo", _AGENT, _P, identity="bot")
    assert exc.value.status_code == 424
    assert "HOST_PAT" not in str(exc.value.detail)


def test_delegated_write_binds_bot_across_rotation_and_expiry(monkeypatch):
    state = {"bot": "BOT-1"}
    _wire_resolver(monkeypatch, lambda: state["bot"])
    for _ in range(5):  # 连续多次代执行：身份稳定
        tok = api._repo_token("acme", "demo", _AGENT, _P, identity="bot")
        assert tok == "BOT-1"
        assert tok.source == "bot"
    state["bot"] = "BOT-2"  # 凭据轮换后取到新凭据
    assert api._repo_token("acme", "demo", _AGENT, _P, identity="bot") == "BOT-2"
    state["bot"] = ""  # 过期/轮换窗口：失败关闭，不写成员账号
    with pytest.raises(HTTPException) as exc:
        api._repo_token("acme", "demo", _AGENT, _P, identity="bot")
    assert exc.value.status_code == 424


def _wire_issue_writes(monkeypatch):
    calls = []

    def _req(provider, method, url, token, payload=None, *a, **k):
        calls.append({"method": method, "url": url, "token": token, "payload": payload})
        if method == "GET":
            return {"title": "issue title", "body": "", "milestone": None}
        return {"number": 640, "title": "issue title", "state": "open", "milestone": None}

    monkeypatch.setattr(api, "_vcs_req", _req)
    monkeypatch.setattr("src.domains.mgmt.public.log_audit", lambda *a, **k: None)
    return calls


@pytest.mark.parametrize("field, value", [("labels", ["bug"]), ("assignee", "bob")])
def test_update_issue_delegated_write_uses_bot_identity(monkeypatch, field, value):
    calls = _wire_issue_writes(monkeypatch)
    identity_args = []

    def _token(owner, repo, user, provider="", *, identity=""):
        identity_args.append(identity)
        src = "bot" if identity == "bot" else "user"
        tok = "BOT" if identity == "bot" else "READ"
        return api._IdentToken(tok, "gitcode:acme/demo", src)

    monkeypatch.setattr(api, "_repo_token", _token)
    api.update_issue("acme", "demo", 640, api.IssueUpdateBody(**{field: value}),
                     user=_AGENT, p=_P)
    assert "bot" in identity_args, "代执行写回必须按机器人身份解析凭据"
    patches = [c for c in calls if c["method"] == "PATCH"]
    assert len(patches) == 1
    assert patches[0]["token"] == "BOT", "写回必须使用机器人 token"


@pytest.mark.parametrize("field, value", [("labels", ["bug"]), ("assignee", "bob")])
def test_update_issue_rejects_user_source_before_write(monkeypatch, field, value):
    calls = _wire_issue_writes(monkeypatch)
    monkeypatch.setattr(api, "_repo_token",
                        lambda *a, **k: api._IdentToken("U", "gitcode:acme/demo", "user"))
    with pytest.raises(HTTPException) as exc:
        api.update_issue("acme", "demo", 640, api.IssueUpdateBody(**{field: value}),
                         user=_AGENT, p=_P)
    assert exc.value.status_code == 403
    assert exc.value.detail["error_code"] == "DELEGATED_IDENTITY_MISMATCH"
    assert not [c for c in calls if c["method"] == "PATCH"], "身份不匹配时不得触达上游写"


def test_create_issue_assignee_uses_bot_identity(monkeypatch):
    calls = _wire_issue_writes(monkeypatch)
    identity_args = []

    def _token(owner, repo, user, provider="", *, identity=""):
        identity_args.append(identity)
        return api._IdentToken("BOT" if identity == "bot" else "READ",
                               "gitcode:acme/demo",
                               "bot" if identity == "bot" else "user")

    monkeypatch.setattr(api, "_repo_token", _token)
    api.create_issue("acme", "demo", api.IssueCreateBody(title="t", assignee="bob"),
                     user=_AGENT, p=_P)
    assert "bot" in identity_args
    posts = [c for c in calls if c["method"] == "POST"]
    assert len(posts) == 1
    assert posts[0]["token"] == "BOT"