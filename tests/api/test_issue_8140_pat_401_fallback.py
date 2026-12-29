from __future__ import annotations

import pytest
from fastapi import HTTPException

import src.api.deps as deps
import src.domains.mgmt.user.credential_health as credential_health
import src.domains.mgmt.user.repo_manager as rm
from src.domains.mgmt.routes import _host_identity, repos as repos_mod
from src.domains.mgmt.user.repo_manager import UpstreamAPIError

_PAT = "pat-token-24chars-000000"
_OAUTH = "oauth-token-24chars-0000"
_BAD_CREDENTIALS = '{"error_message":"Bad credentials"}'
_ACCESS_DENIED = ('{"error_code":403,"error_code_name":"UN_KNOW",'
                  '"error_message":"403 Forbidden - Unauthorized access"}')


class _Resp:
    def __init__(self, status_code: int, text: str = "{}", payload=None):
        self.status_code = status_code
        self.text = text
        self.headers = {}
        self._payload = payload if payload is not None else {}

    def json(self):
        return self._payload


class _FakeRequests:
    def __init__(self, script):
        self.script = list(script)
        self.calls: list[str] = []
        self.exceptions = rm._requests.exceptions

    def _do(self, _method, url, headers=None, timeout=None, **_kw):
        self.calls.append(str((headers or {}).get("Authorization") or ""))
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def get(self, url, headers=None, timeout=None, **kw):
        return self._do("GET", url, headers, timeout, **kw)

    def post(self, url, json=None, headers=None, timeout=None, **kw):
        return self._do("POST", url, headers, timeout, **kw)

    def request(self, method, url, data=None, headers=None, timeout=None, **kw):
        return self._do(method, url, headers, timeout, **kw)

    put = patch = delete = post


def _pat_token(fallback=_OAUTH, *, user_id="u-8140"):
    getter = fallback if callable(fallback) else (lambda value=fallback: value)
    return deps.UserToken(_PAT, credential_kind="pat", pat_fallback=getter,
                          identifier="tester", user_id=user_id, provider="gitcode")


def test_pat_401_retries_oauth_once_and_records_health(monkeypatch):
    seen: list = []
    monkeypatch.setattr(credential_health, "record_credential_failure",
                        lambda *a: seen.append(a) or {"push_credential_health": "expired"})
    fake = _FakeRequests([_Resp(401, _BAD_CREDENTIALS),
                          _Resp(200, '{"login":"me"}', {"login": "me"})])
    monkeypatch.setattr(rm, "_requests", fake)
    tok = _pat_token()

    out = rm._req("GET", "https://gitcode.com/api/v5/user", tok)

    assert out == {"login": "me"}
    assert len(fake.calls) == 2
    assert fake.calls[0].endswith(_PAT)
    assert fake.calls[1].endswith(_OAUTH)
    assert tok._pat_fb_ok is True
    assert len(seen) == 1
    uid, provider, kind, status, reason = seen[0]
    assert (uid, provider, kind, status) == ("u-8140", "gitcode", "pat", 401)
    assert "OAuth" in reason


def test_pat_and_oauth_both_401_retries_once_without_loop(monkeypatch):
    seen: list = []
    monkeypatch.setattr(credential_health, "record_credential_failure",
                        lambda *a: seen.append(a) or {"push_credential_health": "expired"})
    fake = _FakeRequests([_Resp(401, _BAD_CREDENTIALS),
                          _Resp(401, _BAD_CREDENTIALS)])
    monkeypatch.setattr(rm, "_requests", fake)
    tok = _pat_token()

    with pytest.raises(UpstreamAPIError) as ei:
        rm._req("GET", "https://gitcode.com/api/v5/user", tok)

    assert ei.value.status_code == 401
    assert len(fake.calls) == 2
    assert tok._pat_fb_attempted is True
    assert tok._pat_fb_ok is False
    assert tok._pat_fb_outcome == "failed"
    assert len(seen) == 1
    assert "回退也失败" in seen[0][4]


def test_pat_401_without_oauth_marks_pat_expired(monkeypatch):
    seen: list = []
    monkeypatch.setattr(credential_health, "record_credential_failure",
                        lambda *a: seen.append(a) or {"push_credential_health": "expired"})
    fake = _FakeRequests([_Resp(401, _BAD_CREDENTIALS)])
    monkeypatch.setattr(rm, "_requests", fake)
    tok = _pat_token(fallback=lambda: "")

    with pytest.raises(UpstreamAPIError):
        rm._req("GET", "https://gitcode.com/api/v5/user", tok)

    assert len(fake.calls) == 1
    assert tok._pat_fb_outcome == "unavailable"
    assert len(seen) == 1
    assert "无可用" in seen[0][4]


def test_pat_403_scope_fallback_still_works():
    tok = _pat_token()
    assert rm.pat_403_fallback_token(tok, 403, _ACCESS_DENIED) == _OAUTH


def test_with_oauth_token_skips_refresh_after_failed_pat_fallback(monkeypatch):
    import src.api.oauth_token as oauth

    token = _pat_token()
    refresh = {"n": 0}
    monkeypatch.setattr(deps, "get_user_token_for", lambda *a, **k: token)
    monkeypatch.setattr("src.domains.mgmt.user.db.refresh_oauth_token",
                        lambda *a, **k: refresh.__setitem__("n", refresh["n"] + 1) or "")

    def _call(tok):
        tok._pat_fb_status = 401
        tok._pat_fb_attempted = True
        tok._pat_fb_ok = False
        tok._pat_fb_outcome = "failed"
        raise RuntimeError("GitCode API /user failed (401): Bad credentials")

    with pytest.raises(HTTPException) as ei:
        oauth.with_oauth_token({"id": "u-8140", "username": "tester"},
                               "gitcode", _call)

    assert ei.value.status_code == 401
    assert refresh["n"] == 0


def test_resolve_owner_token_preserves_user_token_metadata():
    tok = _pat_token()
    resolved = _host_identity.resolve_owner_token(tok, "user", "api-token")
    assert str(resolved) == _PAT
    assert resolved.credential_kind == "pat"
    assert resolved.pat_fallback() == _OAUTH
    assert resolved.provider == "gitcode"
    assert resolved.user_id == "u-8140"


def test_resolved_owner_token_fallback_reaches_collaborator_and_webhook(monkeypatch):
    monkeypatch.setattr(credential_health, "record_credential_failure",
                        lambda *a: {"push_credential_health": "expired"})
    owner_tok = _host_identity.resolve_owner_token(_pat_token(), "user", "api-token")

    fake = _FakeRequests([_Resp(401, _BAD_CREDENTIALS),
                          _Resp(200, '{"ok":1}', {"ok": 1})])
    monkeypatch.setattr(rm, "_requests", fake)
    ok, err = rm.add_collaborator(owner_tok, "o", "r", "bot", "maintainer")
    assert (ok, err) == (True, "")
    assert len(fake.calls) == 2
    assert fake.calls[1].endswith(_OAUTH)

    hooks_url = "https://x.example/webhook/gitcode"
    fake2 = _FakeRequests([_Resp(401, _BAD_CREDENTIALS),
                           _Resp(200, "[]", [{"id": 55, "url": hooks_url}])])
    monkeypatch.setattr(rm, "_requests", fake2)
    hook_id = rm.find_existing_webhook(owner_tok, "o", "r", hooks_url)
    assert hook_id == 55
    assert len(fake2.calls) == 2
    assert fake2.calls[1].endswith(_OAUTH)


def test_502_detail_distinguishes_credential_subject():
    user_detail = repos_mod._gitcode_webhook_502_detail(
        401, "o", "r", credential="user_token", fallback_state="failed")
    assert "用户 GitCode 凭据" in user_detail["message"]
    assert "PAT" in user_detail["message"]
    assert "全局 bot" not in user_detail["message"]
    assert user_detail["failed_credential"] == "user_token"
    assert user_detail["oauth_fallback"] == "failed"

    repo_detail = repos_mod._gitcode_webhook_502_detail(
        401, "o", "r", credential="repo_bot", fallback_state="not_attempted")
    assert "仓库级机器人" in repo_detail["message"]

    global_detail = repos_mod._gitcode_webhook_502_detail(
        401, "o", "r", credential="global_bot", fallback_state="not_attempted")
    assert "全局 bot 不可用" in global_detail["message"]


def test_host_repo_add_collaborator_401_reports_user_credential_not_global_bot(monkeypatch):
    import types

    marks: list[tuple] = []

    monkeypatch.setattr(repos_mod, "resolve_credential_detailed",
                        lambda *a, **k: types.SimpleNamespace(
                            ok=True, token="api-token", source="user",
                            degraded=(), login="owner"), raising=False)
    monkeypatch.setattr(
        "src.domains.mgmt.auth.credential_resolver.resolve_credential_detailed",
        lambda *a, **k: types.SimpleNamespace(
            ok=True, token="api-token", source="user", degraded=(), login="owner"))
    _pat = _pat_token(fallback=lambda: "")
    monkeypatch.setattr(repos_mod, "get_user_token_for", lambda *a, **k: _pat)
    monkeypatch.setattr(repos_mod, "_repo_listable_providers", lambda: ["gitcode"])
    monkeypatch.setattr(repos_mod, "_hosting_implemented_providers", lambda: ["gitcode"])
    monkeypatch.setattr(repos_mod, "_v5_host_precheck", lambda *a, **k: None)
    monkeypatch.setattr(repos_mod, "_host_status_marker",
                        lambda *a, **k: (lambda status, step="", err="": marks.append((status, step, err))))
    monkeypatch.setattr(repos_mod, "_host_owner_conflict", lambda *a, **k: None)
    monkeypatch.setattr(repos_mod, "_apply_credential_gate",
                        lambda repo_key, payload, **k: payload)
    monkeypatch.setattr("src.domains.mgmt.user.db.get_webhook_url",
                        lambda: "https://x.example/webhook/gitcode")
    monkeypatch.setattr("src.domains.mgmt.user.db._rebuild_webhook_url_for_provider",
                        lambda url, provider: url)
    monkeypatch.setattr("src.domains.mgmt.user.db.get_managed_repo_owner_row_strict",
                        lambda rk: None)
    monkeypatch.setattr(rm, "get_hosting_provider_config", lambda p: {
        "bot_token": "global-bot-token",
        "bot_username": "grape_bot",
        "find_webhook": lambda *a, **k: None,
        "setup_webhook": lambda *a, **k: 1,
        "remove_webhook": lambda *a, **k: None,
        "webhook_url_suffix": "/webhook/gitcode",
        "db_token_field": "gitcode_webhook_token",
        "db_bot_token_field": "bot_gitcode_token",
        "setup_webhook_kwargs": lambda secret, token, path_b: {},
        "webhook_dialect": "gitee_v5",
    })
    # base 侧托管在 precheck 前先用 global bot 探维护者权限，缺权限时
    # ensure_bot_maintainer 用 owner_token 邀请机器人；此处模拟该路径上
    # owner PAT 401（_pat_fb_status=401 / outcome=unavailable），host_repo
    # 必须归因为用户凭据 502，而不是误报全局 bot。
    monkeypatch.setattr(rm, "bot_is_maintainer", lambda *a, **k: False)

    def _fake_ensure_maintainer(*_a, **_k):
        rm._mark_pat_fallback_outcome(_pat, 401, "unavailable")
        return {"ok": False, "bot_status": "invite_failed", "reason": "invite_failed"}

    monkeypatch.setattr(rm, "ensure_bot_maintainer", _fake_ensure_maintainer)
    monkeypatch.setattr(
        repos_mod, "_ensure_bot_identity_for_hosting",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("should not reach later invite")))
    monkeypatch.setattr(credential_health, "record_credential_failure",
                        lambda *a: {"push_credential_health": "expired"})

    class _Body:
        full_name = "owner/repo"
        org_id = ""

    with pytest.raises(HTTPException) as ei:
        repos_mod.host_repo(_Body(), {"id": "u-8140", "username": "tester"},
                            provider="gitcode")

    assert ei.value.status_code == 502
    detail = ei.value.detail
    assert detail["failed_credential"] == "user_token"
    assert "用户 GitCode 凭据" in detail["message"]
    assert "全局 bot" not in detail["message"]
    assert all(step != "path_b_fallback" for _s, step, _e in marks)


def test_gitcode_verify_token_and_probe_use_shared_401_fallback(monkeypatch):
    from src.domains.mgmt.vcs.gitcode import GitCodeProvider
    import src.domains.mgmt.user.repo_ownership as ownership

    monkeypatch.setattr(credential_health, "record_credential_failure",
                        lambda *a: {"push_credential_health": "expired"})
    fake = _FakeRequests([_Resp(401, _BAD_CREDENTIALS),
                          _Resp(200, '{"login":"owner"}', {"login": "owner"})])
    monkeypatch.setattr(rm, "_requests", fake)
    tok = _pat_token()

    assert GitCodeProvider().verify_token(tok) == {"login": "owner"}
    assert len(fake.calls) == 2
    assert tok._pat_fb_ok is True

    fake2 = _FakeRequests([_Resp(401, _BAD_CREDENTIALS),
                           _Resp(200, '{"login":"owner"}', {"login": "owner"})])
    monkeypatch.setattr(rm, "_requests", fake2)
    tok2 = _pat_token()
    monkeypatch.setattr(ownership, "with_oauth_token", lambda u, p, fn: fn(tok2))
    monkeypatch.setattr(rm, "vcs_user_login",
                        lambda provider, token: GitCodeProvider().verify_token(token).get("login", ""))

    out = ownership._probe_vcs_maintainer(
        {"id": "u-8140", "username": "tester"}, "gitcode", "owner", "repo")

    assert out["state"] == "pass"
    assert out["credential_used"] == "oauth_fallback"
    assert len(fake2.calls) == 2


def test_record_credential_failure_does_not_project_host_status(monkeypatch):
    from types import SimpleNamespace

    calls: list = []
    monkeypatch.setattr(credential_health, "_public", lambda: SimpleNamespace(
        set_credential_health_any=lambda *a: calls.append(("cred", a)) or 1))
    monkeypatch.setattr(credential_health, "_project_host_status",
                        lambda *a, **k: calls.append(("project", a)))
    monkeypatch.setattr(credential_health, "_record_health_metric", lambda *a: None)

    out = credential_health.record_credential_failure(
        "u-8140", "gitcode", "pat", 401, "上游 401（令牌失效或被吊销）")

    assert out and out["push_credential_health"] == "expired"
    assert len(calls) == 1 and calls[0][0] == "cred"
    assert calls[0][1][0:4] == ("u-8140", "gitcode", "pat", "expired")