"""Issue #7632：托管守卫——未注册平台拒绝、纯 PAT 链路、修复正向与失败语义。

锁定三条口径：

1. 调用方点名的平台未在平台卡目录注册 → 422 ``PLATFORM_NOT_REGISTERED``，不得被
   token 兜底改投另一个平台（repo_key 前缀与 webhook 地址会跟着错）。
2. 纯 PAT 链路（``auth_type`` 非 OAuth）走修复全程不得触碰 OAuth 换取：token 只能
   来自已绑定的 PAT。
3. 修复的正向路径复用上游既有 hook；失败路径一律非 2xx，并跑一次失败对账。
"""
from __future__ import annotations

import pytest


def _err(status: int, headers: dict | None = None):
    class _E(Exception):
        pass

    e = _E(f"upstream failed ({status})")
    e.status_code = status
    e.headers = headers or {}
    return e


def _patch_repair(monkeypatch, *, find=None, setup=None, reuse=None, reconcile=None):
    """修复入口的最小依赖面：token / 平台卡 / 权限守卫 / 平台卡 webhook 函数。"""
    from src.domains.mgmt.routes import repos as R

    seen = {"find": [], "setup": [], "reconcile": []}
    monkeypatch.setattr(
        "src.domains.mgmt.repo_key_resolve.resolve_repo_key",
        lambda full_name, provider="": (f"gitcode:{full_name}", []))
    monkeypatch.setattr(
        "src.domains.mgmt.user.db.resolve_managed_repo_key", lambda o, r: None)
    monkeypatch.setattr("src.api.deps.check_repo_access", lambda *a, **k: None)
    monkeypatch.setattr(R, "get_user_token_for",
                        lambda username, user_id=0, provider="": "tok-pat")
    monkeypatch.setattr(R, "_host_status_marker",
                        lambda *a, **k: (lambda *x, **y: None))
    monkeypatch.setattr(R, "_post_failure_reconcile",
                        lambda *a, **k: (seen["reconcile"].append(a), None)[-1])
    monkeypatch.setattr(
        "src.domains.mgmt.user.repo_manager.bot_is_maintainer",
        lambda *a, **k: True)
    monkeypatch.setattr("src.domains.mgmt.user.repo_manager.invite_bot_collaborator",
                        lambda *a, **k: True)
    monkeypatch.setattr("src.domains.mgmt.user.db.get_webhook_url",
                        lambda: "http://localhost:8080/webhook/gitcode")
    # Issue #7632 认领闸门：本文件的仓都是「无托管人」，认领资格另有
    # tests/mgmt/test_issue_7632_claim_gate.py 专项覆盖；这里只保留失败出口/对账语义。
    monkeypatch.setattr("src.domains.mgmt.user.org_db.get_org_ids_by_repo_key",
                        lambda rk: [])
    monkeypatch.setattr(R, "_claim_allowed", lambda user, rk: True)

    def _find(*a, **k):
        seen["find"].append(a)
        if isinstance(find, BaseException):
            raise find
        if callable(find) and not isinstance(find, int):
            return find(*a, **k)
        return find

    def _setup(*a, **k):
        seen["setup"].append(a)
        return setup

    cfg = {
        "bot_token": "bot-token",
        "bot_username": "grape_bot",
        "webhook_path_b": False,
        "find_webhook": _find,
        "setup_webhook": _setup if setup is None or isinstance(setup, int) else setup,
        "remove_webhook": lambda *a, **k: None,
        "webhook_url_suffix": "/webhook/gitcode",
        "db_token_field": "gitcode_webhook_token",
        "db_bot_token_field": "bot_gitcode_token",
        "setup_webhook_kwargs": lambda secret, token, path_b: {},
        "webhook_dialect": "",
    }
    monkeypatch.setattr(
        "src.domains.mgmt.user.repo_manager.get_hosting_provider_config",
        lambda provider: cfg)
    if reuse is not None:
        monkeypatch.setattr(R, "resolve_webhook_reuse", lambda *a, **k: reuse)
    return R, seen


def test_repair_host_rejecting_unregistered_platform_is_422():
    """点名未注册平台：显式 422，不按 token 兜底改投默认平台。"""
    from fastapi import HTTPException
    from src.domains.mgmt.routes import repos as R

    class _Body:
        full_name = "owner/repo"
        org_id = ""

    user = {"id": 1, "username": "u", "auth_type": "pat"}
    with pytest.raises(HTTPException) as ei:
        R.host_repo(_Body(), user, provider="unknownxyz")
    assert ei.value.status_code == 422
    assert ei.value.detail["error_code"] == "PLATFORM_NOT_REGISTERED"


def test_repair_host_reuse_failure_is_409_not_success(monkeypatch):
    """复用判定失败（旧 hook 删不掉）：409 + webhook_mismatch，不是 200 带 error。"""
    from fastapi import HTTPException
    from src.domains.mgmt.user.repo_manager import WEBHOOK_REUSE_ERROR

    R, seen = _patch_repair(
        monkeypatch,
        find=4711,
        reuse={"action": WEBHOOK_REUSE_ERROR, "hook_id": 4711, "secret": "S",
               "reason": "remove failed", "verified": False})
    with pytest.raises(HTTPException) as ei:
        R.repair_host("owner", "repo", provider="gitcode",
                      user={"id": 1, "username": "u", "auth_type": "pat"})
    assert ei.value.status_code == 409
    assert ei.value.detail["error_code"] == "webhook_mismatch"
    assert seen["setup"] == [], "复用失败不得再建 hook"
    assert len(seen["reconcile"]) == 1, "复用失败出口须对账一次"
    assert seen["reconcile"][0][0] == "gitcode:owner/repo"


def test_repair_host_create_failure_is_non_2xx_and_reconciles(monkeypatch):
    """建 hook 被上游拒绝：非 2xx + 权限文案，并跑一次失败对账（不改变失败结论）。"""
    from fastapi import HTTPException

    R, seen = _patch_repair(monkeypatch, find=_err(404), setup=_err(403))
    with pytest.raises(HTTPException) as ei:
        R.repair_host("owner", "repo", provider="gitcode",
                      user={"id": 1, "username": "u", "auth_type": "pat"})
    exc = ei.value
    assert exc.status_code in (403, 502), exc.detail
    assert exc.detail.get("error_code"), exc.detail
    assert len(seen["reconcile"]) == 1, "失败出口须对账一次"
    assert seen["reconcile"][0][0] == "gitcode:owner/repo"


def test_pat_only_repair_reuses_upstream_hook_without_oauth(monkeypatch):
    """纯 PAT 正向路径：复用上游既有 hook，全程不换 OAuth，不触发重建。"""
    from src.domains.mgmt.routes import repos as R
    from src.domains.mgmt.user.repo_manager import WEBHOOK_REUSE_REUSE

    def _no_oauth(*a, **k):
        raise AssertionError("纯 PAT 链路不得调用 OAuth 换取")

    monkeypatch.setattr(R, "with_oauth_token", _no_oauth)
    R, seen = _patch_repair(
        monkeypatch, find=4711,
        reuse={"action": WEBHOOK_REUSE_REUSE, "hook_id": 4711, "secret": "S-LOCAL",
               "verified": True, "reason": "owner mode secret present"})
    out = R.repair_host("owner", "repo", provider="gitcode",
                        user={"id": 1, "username": "u", "auth_type": "pat"})
    assert out["status"] == "ok", out
    assert out["webhook_id"] == 4711, out
    assert seen["setup"] == [], "复用命中不得再建 hook"
    assert seen["find"], "复用判定前必须先查上游 hook"

def test_create_new_repo_failure_exit_reconciles(monkeypatch):
    """创建并托管终态失败：兜底注册后对账一次（吞错，不改失败返回）。"""
    from src.domains.mgmt.routes import repos as R
    from src.kernel.session_manager import db, db_lock

    repo_key = "gitcode:owner/newrepo7632"
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (repo_key,))
        try:
            c.execute("DELETE FROM user_repos WHERE repo_key=?", (repo_key,))
        except Exception:
            pass
        db.commit()

    seen = []
    monkeypatch.setattr(R, "_post_failure_reconcile",
                        lambda *a, **k: seen.append(a))
    monkeypatch.setattr(R, "get_user_token_for",
                        lambda *a, **k: "tok-user")
    monkeypatch.setattr(R, "_fetch_and_cache", lambda *a, **k: [])
    monkeypatch.setattr("src.api.session_store.ensure_default_agent_sessions",
                        lambda *a, **k: None)
    monkeypatch.setattr("src.domains.mgmt.user.db.get_webhook_url",
                        lambda: "http://localhost:8080/webhook/gitcode")

    class _Prov:
        def create_repo(self, api_token="", name="", description="",
                        private=False, **kw):
            return {"full_name": "owner/newrepo7632", "owner": "owner",
                    "name": name}

    monkeypatch.setattr("src.domains.mgmt.vcs.create_provider",
                        lambda provider="": _Prov())

    def _find(*a, **k):
        raise RuntimeError("GitCode API POST /hooks failed (403)")

    cfg = {
        "bot_token": "",
        "bot_username": "grape_bot",
        "find_webhook": _find,
        "setup_webhook": lambda *a, **k: 1,
        "remove_webhook": lambda *a, **k: None,
        "webhook_url_suffix": "/webhook/gitcode",
        "db_token_field": "gitcode_webhook_token",
        "db_bot_token_field": "bot_gitcode_token",
        "setup_webhook_kwargs": lambda secret, token, path_b: {},
        "webhook_dialect": "gitee_v5",
    }
    monkeypatch.setattr(
        "src.domains.mgmt.user.repo_manager.get_hosting_provider_config",
        lambda provider: cfg)
    monkeypatch.setattr(R, "_host_after_create_sleep", lambda s: None)

    user = {"id": 1, "username": "u7632", "auth_type": "jwt"}
    body = R.CreateRepoBody(name="newrepo7632", provider="gitcode",
                            host_after_create=True)
    try:
        out = R.create_new_repo(body, user)
        assert out.get("hosted") is False, out
        assert len(seen) == 1, "终态失败出口须对账一次"
        assert seen[0][0] == repo_key
    finally:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM managed_repos WHERE repo_key=?", (repo_key,))
            try:
                c.execute("DELETE FROM user_repos WHERE repo_key=?", (repo_key,))
            except Exception:
                pass
            db.commit()


def test_host_repo_github_failure_exit_reconciles(monkeypatch):
    """host_repo GitHub 分支异常出口同样对账一次。"""
    import types

    from fastapi import HTTPException
    from src.domains.mgmt.routes import repos as R

    seen = []
    monkeypatch.setattr(R, "_post_failure_reconcile",
                        lambda *a, **k: seen.append(a))
    monkeypatch.setattr(
        "src.domains.mgmt.auth.credential_resolver.resolve_credential_detailed",
        lambda *a, **kw: types.SimpleNamespace(
            ok=True, token="tok-global-bot", source="global", degraded=[]))
    monkeypatch.setattr(R, "get_user_token_for",
                        lambda *a, **kw: "tok-user-oauth")
    monkeypatch.setattr(R, "with_oauth_token",
                        lambda u, p, fn, *a, **kw: fn("tok-user-oauth"))
    monkeypatch.setattr(R, "_repo_listable_providers", lambda: ["github"])
    monkeypatch.setattr(R, "_hosting_implemented_providers", lambda: ["github"])
    monkeypatch.setattr(R, "_host_status_marker",
                        lambda *a, **kw: (lambda *x, **y: None))
    monkeypatch.setattr(R, "_try_github_bot_collaborator",
                        lambda *a, **kw: {"bot_collaborator_needed": True,
                                          "bot_status": "ok"})
    monkeypatch.setattr("src.api.session_store.ensure_default_agent_sessions",
                        lambda *a, **kw: None)
    monkeypatch.setattr("src.domains.runtime.onboarding.cleanup_stale_repo_data",
                        lambda *a, **kw: None)
    monkeypatch.setattr("src.domains.mgmt.user.db.get_webhook_url",
                        lambda: "https://grape.example.com")
    monkeypatch.setattr(
        "src.domains.mgmt.user.db._rebuild_webhook_url_for_provider",
        lambda url, provider: url + "/webhook/" + provider)

    def _gh_req(method, url, token, *a, **kw):
        if url.endswith("/user"):
            return {"login": "owner"}
        return {"owner": {"login": "owner"}, "permissions": {"admin": True}}

    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._github_req", _gh_req)

    def _boom(*a, **kw):
        raise RuntimeError("GitHub API POST /hooks failed (403)")

    cfg = {
        "bot_token": "tok-global-bot",
        "bot_username": "grape_bot",
        "webhook_path_b": False,
        "webhook_dialect": "github_web",
        "find_webhook": lambda *a, **kw: None,
        "setup_webhook": _boom,
        "remove_webhook": lambda *a, **kw: None,
        "db_token_field": "github_webhook_token",
        "db_bot_token_field": "bot_github_token",
        "setup_webhook_kwargs": lambda secret, wh_token, path_b: (
            {"webhook_secret": secret} if path_b else {}),
    }
    monkeypatch.setattr(
        "src.domains.mgmt.user.repo_manager.get_hosting_provider_config",
        lambda provider: cfg)
    monkeypatch.setattr(
        "src.domains.mgmt.user.repo_manager._dialect_of",
        lambda provider: "github_web")

    class _Body:
        full_name = "owner/ghfail7632"

    user = {"id": 1, "username": "u7632", "auth_type": "jwt"}
    with pytest.raises(HTTPException):
        R.host_repo(_Body(), user, provider="github")
    assert len(seen) == 1, "GitHub 分支失败出口须对账一次"
    assert seen[0][0] == "github:owner/ghfail7632"
    assert seen[0][4] == "tok-user-oauth"


def _drop_repo_row(repo_key: str) -> None:
    from src.kernel.session_manager import db, db_lock

    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (repo_key,))
        try:
            c.execute("DELETE FROM user_repos WHERE repo_key=?", (repo_key,))
        except Exception:
            pass
        db.commit()


def test_repair_host_creates_hook_when_upstream_hooks_list_is_empty(monkeypatch):
    """上游 hooks 返回 [] 是首次托管的常态：修复入口应继续建 hook 并成功。"""
    from functools import partial

    from src.domains.mgmt.user import repo_manager as rm

    repo_key = "gitcode:owner/repair-nohook7632"
    _drop_repo_row(repo_key)
    monkeypatch.setattr(rm, "_req", lambda *a, **k: [])
    real_find = partial(rm.find_existing_webhook, api_base="https://gitcode.com")
    R, seen = _patch_repair(monkeypatch, find=real_find, setup=8123)
    try:
        out = R.repair_host("owner", "repair-nohook7632", provider="gitcode",
                            user={"id": 1, "username": "u", "auth_type": "pat"})
        assert out["status"] == "ok", out
        assert out["webhook_id"] == 8123, out
        assert len(seen["setup"]) == 1, "空列表确认无 hook 后必须建 hook"
        assert seen["find"], "建 hook 前必须先查上游"
    finally:
        _drop_repo_row(repo_key)


def test_create_new_repo_hosts_when_upstream_hooks_list_is_empty(monkeypatch):
    """建仓托管：上游 hooks 返回 [] 时正常建 hook 并返回 hosted=true。"""
    from functools import partial

    from src.domains.mgmt.routes import repos as R
    from src.domains.mgmt.user import repo_manager as rm

    repo_key = "gitcode:owner/newhost-nohook7632"
    _drop_repo_row(repo_key)
    monkeypatch.setattr(R, "get_user_token_for", lambda *a, **k: "tok-user")
    monkeypatch.setattr(R, "_fetch_and_cache", lambda *a, **k: [])
    monkeypatch.setattr("src.api.session_store.ensure_default_agent_sessions",
                        lambda *a, **k: None)
    monkeypatch.setattr("src.domains.mgmt.user.db.get_webhook_url",
                        lambda: "http://localhost:8080/webhook/gitcode")
    monkeypatch.setattr(rm, "_req", lambda *a, **k: [])

    class _Prov:
        def create_repo(self, api_token="", name="", description="",
                        private=False, **kw):
            return {"full_name": "owner/newhost-nohook7632", "owner": "owner",
                    "name": name}

    monkeypatch.setattr("src.domains.mgmt.vcs.create_provider",
                        lambda provider="": _Prov())

    real_find = partial(rm.find_existing_webhook, api_base="https://gitcode.com")
    cfg = {
        "bot_token": "",
        "bot_username": "grape_bot",
        "find_webhook": real_find,
        "setup_webhook": lambda *a, **k: 4711,
        "remove_webhook": lambda *a, **k: None,
        "webhook_url_suffix": "/webhook/gitcode",
        "db_token_field": "gitcode_webhook_token",
        "db_bot_token_field": "bot_gitcode_token",
        "setup_webhook_kwargs": lambda secret, token, path_b: {},
        "webhook_dialect": "gitee_v5",
    }
    monkeypatch.setattr(
        "src.domains.mgmt.user.repo_manager.get_hosting_provider_config",
        lambda provider: cfg)
    monkeypatch.setattr(R, "_host_after_create_sleep", lambda s: None)

    body = R.CreateRepoBody(name="newhost-nohook7632", provider="gitcode",
                            host_after_create=True)
    try:
        out = R.create_new_repo(body, {"id": 1, "username": "u7632", "auth_type": "jwt"})
        assert out.get("hosted") is True, out
        assert out.get("webhook_id") == 4711, out
    finally:
        _drop_repo_row(repo_key)


def test_host_repo_generic_creates_hook_when_upstream_hooks_list_is_empty(monkeypatch):
    """通用托管入口：上游 hooks 返回 [] 时继续建 hook，不因空列表中止。"""
    import types
    from functools import partial

    from src.domains.mgmt.routes import repos as R
    from src.domains.mgmt.user import repo_manager as rm

    repo_key = "gitcode:owner/gen-nohook7632"
    _drop_repo_row(repo_key)
    monkeypatch.setattr(
        "src.domains.mgmt.auth.credential_resolver.resolve_credential_detailed",
        lambda *a, **kw: types.SimpleNamespace(
            ok=True, token="tok-user", source="user", degraded=[], login="owner"))
    monkeypatch.setattr(R._host_identity, "resolve_owner_token",
                        lambda *a, **kw: "tok-user")
    monkeypatch.setattr(R, "with_oauth_token",
                        lambda u, p, fn, *a, **kw: fn("tok-user"))
    monkeypatch.setattr(R, "get_user_token_for", lambda *a, **kw: "tok-user")
    monkeypatch.setattr(R, "_repo_listable_providers", lambda: ["gitcode"])
    monkeypatch.setattr(R, "_hosting_implemented_providers", lambda: ["gitcode"])
    monkeypatch.setattr(R, "_v5_host_precheck", lambda *a, **k: None)
    monkeypatch.setattr(R, "_host_status_marker",
                        lambda *a, **kw: (lambda *x, **y: None))
    monkeypatch.setattr(R, "_host_owner_conflict", lambda *a, **k: None)
    monkeypatch.setattr(R, "_apply_credential_gate",
                        lambda repo_key, payload, **kw: payload)
    monkeypatch.setattr("src.domains.mgmt.user.db.get_webhook_url",
                        lambda: "http://localhost:8080")
    monkeypatch.setattr(
        "src.domains.mgmt.user.db._rebuild_webhook_url_for_provider",
        lambda url, provider: url + "/webhook/" + provider)
    monkeypatch.setattr(rm, "_req", lambda *a, **k: [])

    real_find = partial(rm.find_existing_webhook, api_base="https://gitcode.com")
    seen = {"setup": []}

    def _setup(*a, **k):
        seen["setup"].append(a)
        return 6123

    cfg = {
        "bot_token": "",
        "bot_username": "grape_bot",
        "webhook_path_b": True,
        "find_webhook": real_find,
        "setup_webhook": _setup,
        "remove_webhook": lambda *a, **k: None,
        "webhook_url_suffix": "/webhook/gitcode",
        "db_token_field": "gitcode_webhook_token",
        "db_bot_token_field": "bot_gitcode_token",
        "setup_webhook_kwargs": lambda secret, token, path_b: {},
        "webhook_dialect": "gitee_v5",
    }
    monkeypatch.setattr(
        "src.domains.mgmt.user.repo_manager.get_hosting_provider_config",
        lambda provider: cfg)

    class _Body:
        full_name = "owner/gen-nohook7632"
        org_id = ""

    try:
        out = R.host_repo(_Body(), {"id": 1, "username": "u7632", "auth_type": "jwt"},
                          provider="gitcode")
        assert out.get("webhook_id") == 6123, out
        assert len(seen["setup"]) == 1, "空列表确认无 hook 后必须建 hook"
    finally:
        _drop_repo_row(repo_key)
