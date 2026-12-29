import asyncio
import uuid

import pytest
from fastapi import HTTPException

from src.domains.mgmt.routes import repos as repos_mod
from src.domains.mgmt.routes import templates as templates_mod
from src.domains.mgmt.user import repo_ownership as ownership_mod
from src.domains.mgmt.user import repo_manager as repo_manager_mod
from src.kernel.session_manager import db, db_lock

REPO_KEY = "gitcode:example-org/example-repo"
USER = {"id": "u-1", "username": "user-a"}


@pytest.fixture(scope="module", autouse=True)
def _init_db():
    from src.api import db_setup
    db_setup.init_database()


def _cleanup(repo_key):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (repo_key,))
        c.execute("DELETE FROM user_repos WHERE repo_key=?", (repo_key,))
        db.commit()


def _wire_create(monkeypatch, *, webhook_url="http://localhost:8080/webhook/gitcode",
                 find_fn=None, setup_fn=None):
    suffix = uuid.uuid4().hex[:8]
    repo_name = f"i8357{suffix}"
    repo_key = f"gitcode:owner/{repo_name}"
    _cleanup(repo_key)

    class _Prov:
        def create_repo(self, api_token="", name="", description="", private=False, **kw):
            return {"full_name": f"owner/{name}", "owner": "owner", "name": name}

    cfg = {
        "bot_token": "",
        "bot_username": "grape_bot",
        "find_webhook": find_fn or (lambda *a, **k: None),
        "setup_webhook": setup_fn or (lambda *a, **k: 87693),
        "remove_webhook": lambda *a, **k: None,
        "webhook_url_suffix": "/webhook/gitcode",
        "db_token_field": "gitcode_webhook_token",
        "db_bot_token_field": "bot_gitcode_token",
        "setup_webhook_kwargs": lambda secret, token, path_b: {},
        "webhook_dialect": "gitee_v5",
    }
    monkeypatch.setattr(repos_mod, "get_user_token_for", lambda *a, **k: "tok-user")
    monkeypatch.setattr(repos_mod, "with_oauth_token",
                        lambda user, provider, fn, *a, **k: fn("tok-user"))
    monkeypatch.setattr(repos_mod, "_assert_owner_visible", lambda *a, **k: None)
    monkeypatch.setattr(repos_mod, "_precheck_repo_create_duplicate", lambda *a, **k: None)
    monkeypatch.setattr(repos_mod, "_fetch_and_cache", lambda *a, **k: [])
    monkeypatch.setattr(repos_mod, "_host_after_create_sleep", lambda s: None)
    monkeypatch.setattr("src.api.session_store.ensure_default_agent_sessions",
                        lambda *a, **k: None)
    monkeypatch.setattr("src.domains.mgmt.vcs.create_provider", lambda provider="": _Prov())
    monkeypatch.setattr("src.domains.mgmt.user.db.get_webhook_url", lambda: webhook_url)
    monkeypatch.setattr(
        "src.domains.mgmt.user.repo_manager.get_hosting_provider_config",
        lambda provider: cfg)
    return repo_name, repo_key


def test_create_repo_body_defaults_to_host_after_create():
    assert repos_mod.CreateRepoBody(name="repo").host_after_create is True


def test_create_repo_body_explicit_false_disables_host_after_create():
    assert repos_mod.CreateRepoBody(name="repo", host_after_create=False).host_after_create is False


def test_create_new_repo_defaults_to_auto_host(monkeypatch):
    repo_name, repo_key = _wire_create(monkeypatch)
    try:
        out = repos_mod.create_new_repo(
            repos_mod.CreateRepoBody(name=repo_name, provider="gitcode"),
            {"id": 1, "username": "u8357", "auth_type": "jwt"})
        assert out["hosted"] is True
        assert out["webhook_id"] == 87693
        assert out["error_code"] == ""
        assert out["step"] == ""
        assert out["host_warning"] == ""
    finally:
        _cleanup(repo_key)


def test_create_new_repo_explicit_false_skips_hosting(monkeypatch):
    repo_name, repo_key = _wire_create(monkeypatch)
    try:
        out = repos_mod.create_new_repo(
            repos_mod.CreateRepoBody(name=repo_name, provider="gitcode",
                                     host_after_create=False),
            {"id": 1, "username": "u8357", "auth_type": "jwt"})
        assert out["hosted"] is False
        assert "webhook_id" not in out
        assert repos_mod.user_db.get_host_detail(repo_key).get("status") in ("", None)
    finally:
        _cleanup(repo_key)


def test_create_new_repo_missing_webhook_returns_structured_error(monkeypatch):
    repo_name, repo_key = _wire_create(monkeypatch, webhook_url="")
    try:
        out = repos_mod.create_new_repo(
            repos_mod.CreateRepoBody(name=repo_name, provider="gitcode"),
            {"id": 1, "username": "u8357", "auth_type": "jwt"})
        assert out["hosted"] is False
        assert out["error_code"] == "WEBHOOK_URL_NOT_CONFIGURED"
        assert out["step"] == "configure_webhook_url"
        assert out["host_warning"]
        assert out["host_status"] == "webhook_missing"
        row = repos_mod.user_db.get_host_detail(repo_key)
        assert row.get("status") == "webhook_missing"
    finally:
        _cleanup(repo_key)


def test_create_new_repo_host_failure_returns_structured_error(monkeypatch):
    def _forbidden(*a, **k):
        raise RuntimeError("GitCode API POST /hooks failed (403)")

    repo_name, repo_key = _wire_create(monkeypatch, find_fn=_forbidden)
    try:
        out = repos_mod.create_new_repo(
            repos_mod.CreateRepoBody(name=repo_name, provider="gitcode"),
            {"id": 1, "username": "u8357", "auth_type": "jwt"})
        assert out["hosted"] is False
        assert out["error_code"] == "PERMISSION_DENIED"
        assert out["step"] == "create_webhook"
        assert out["host_warning"]
        assert out["host_status"] == "webhook_missing"
    finally:
        _cleanup(repo_key)


def _patch_template(monkeypatch, host_fn):
    class _Adapter:
        def verify_token(self, token):
            return {"login": "me"}

        def create_repo(self, token, name, description="", owner="", private=False, **kw):
            return {"full_name": f"{owner or 'me'}/{name}"}

    monkeypatch.setattr(templates_mod, "_find_template", lambda tid: {
        "template": {"id": "tpl", "source": "local", "default_repo_name": "tpl-repo",
                     "scene_id": ""},
        "scene_id": ""})
    monkeypatch.setattr(templates_mod, "get_user_token_for", lambda *a, **k: "tok")
    monkeypatch.setattr(templates_mod, "_load_global_bot_config", lambda provider="gitcode": ("", "grape_bot"))
    monkeypatch.setattr(templates_mod, "precheck_template_source", lambda *a, **k: None)
    monkeypatch.setattr(templates_mod, "push_template_to_repo",
                        lambda *a, **k: {"ok": True, "pushed_to": "main"})
    monkeypatch.setattr("src.domains.mgmt.vcs.create_provider", lambda provider="": _Adapter())
    monkeypatch.setattr("src.api.oauth_token.with_oauth_token",
                        lambda user, provider, fn, *a, **k: fn("tok"))
    monkeypatch.setattr("src.domains.mgmt.routes.repos.host_repo", host_fn)
    monkeypatch.setattr("src.domains.runtime.onboarding.trigger_onboarding",
                        lambda *a, **k: {"ok": True})
    monkeypatch.setattr("src.domains.runtime.onboarding.cleanup_stale_repo_data",
                        lambda *a, **k: None)


@pytest.mark.parametrize("status,detail,expected_code,expected_step", [
    (400, {"code": 400, "error_code": "WEBHOOK_URL_NOT_CONFIGURED",
           "message": "webhook_url not configured", "step": "configure_webhook_url",
           "host_status": "webhook_missing"},
     "WEBHOOK_URL_NOT_CONFIGURED", "configure_webhook_url"),
    (400, {"code": 400, "error_code": "TOKEN_NOT_BOUND",
           "message": "缺少该平台的用户令牌", "missing": ["token"], "step": "owner_token"},
     "TOKEN_NOT_BOUND", "owner_token"),
    (429, {"code": 429, "error_code": "RATE_LIMITED", "message": "操作过于频繁",
           "step": "precheck_permission", "retryable": True},
     "RATE_LIMITED", "precheck_permission"),
    (503, {"code": 503, "error_code": "REPO_CLAIM_PROBE_UNAVAILABLE",
           "message": "暂时无法确认你的仓库权限，请稍后重试", "retryable": True},
     "REPO_CLAIM_PROBE_UNAVAILABLE", "host_repo"),
])
def test_template_host_failure_returns_structured_error(
        monkeypatch, status, detail, expected_code, expected_step):
    def _boom(body, user, provider=""):
        raise HTTPException(status_code=status, detail=detail)

    _patch_template(monkeypatch, _boom)
    body = templates_mod.CreateTemplateRequest(
        template_id="tpl", repo_name="tpl-repo", provider="gitcode")
    data = asyncio.run(templates_mod.create_from_template(
        body, user={"id": 1, "username": "me", "auth_type": "jwt"}))
    assert data["webhook_id"] == 0
    assert data["hosted"] is False
    assert data["error_code"] == expected_code
    assert data["step"] == expected_step
    assert data["host_warning"]
    assert "托管成功" not in data["message"]


def test_template_host_generic_failure_returns_structured_error(monkeypatch):
    def _boom(body, user, provider=""):
        raise RuntimeError("webhook boom")

    _patch_template(monkeypatch, _boom)
    body = templates_mod.CreateTemplateRequest(
        template_id="tpl", repo_name="tpl-repo", provider="gitcode")
    data = asyncio.run(templates_mod.create_from_template(
        body, user={"id": 1, "username": "me", "auth_type": "jwt"}))
    assert data["webhook_id"] == 0
    assert data["hosted"] is False
    assert data["error_code"] == "HOST_FAILED"
    assert data["step"] == "host_repo"
    assert "webhook boom" in data["host_warning"]


def test_template_host_success_marks_hosted(monkeypatch):
    def _ok(body, user, provider=""):
        return {"webhook_id": 123, "message": "仓库托管成功"}

    _patch_template(monkeypatch, _ok)
    body = templates_mod.CreateTemplateRequest(
        template_id="tpl", repo_name="tpl-repo", provider="gitcode")
    data = asyncio.run(templates_mod.create_from_template(
        body, user={"id": 1, "username": "me", "auth_type": "jwt"}))
    assert data["webhook_id"] == 123
    assert data["hosted"] is True
    assert data["error_code"] == ""
    assert data["step"] == ""
    assert data["host_warning"] == ""


def _patch_probe(monkeypatch, *, login="user-a", perm=None, login_exc=None,
                 oauth_exc=None, row_org="", org_ids=(), role="member"):
    monkeypatch.setattr(
        "src.domains.mgmt.user.db.get_managed_repo_owner_row_strict",
        lambda rk: {"org_id": row_org, "host_user_id": "u-2"})
    monkeypatch.setattr(
        "src.domains.mgmt.user.org_db.get_org_ids_by_repo_key",
        lambda rk: list(org_ids))
    monkeypatch.setattr(
        "src.domains.mgmt.user.org_db.get_member_role",
        lambda uid, oid: role)
    monkeypatch.setattr(
        "src.kernel.repo_key.parse_repo_key",
        lambda rk: ("gitcode", "example-org", "example-repo"))
    monkeypatch.setattr(
        "src.domains.runtime.public.get_platform_card", lambda provider: None)

    def _with_token(user, provider, fn):
        if oauth_exc is not None:
            raise oauth_exc
        return fn("tok")

    monkeypatch.setattr(ownership_mod, "with_oauth_token", _with_token)

    def _login(provider, token):
        if login_exc is not None:
            raise login_exc
        return login

    monkeypatch.setattr(repo_manager_mod, "vcs_user_login", _login)
    monkeypatch.setattr(repo_manager_mod, "vcs_user_permission", lambda *a, **k: perm)
    monkeypatch.setattr(ownership_mod, "log_audit", lambda *a, **k: None)


def test_claim_probe_rate_limited_is_retryable_not_403(monkeypatch):
    _patch_probe(monkeypatch, login_exc=repo_manager_mod._RateLimitedError("HTTP 429"))
    with pytest.raises(HTTPException) as ei:
        ownership_mod._claim_allowed(USER, REPO_KEY)
    assert ei.value.status_code == 429
    assert ei.value.detail["error_code"] == "REPO_CLAIM_PROBE_RATE_LIMITED"
    assert ei.value.detail["retryable"] is True
    assert "权限不足" not in ei.value.detail["message"]


def test_claim_probe_upstream_failure_is_retryable_503(monkeypatch):
    _patch_probe(monkeypatch, login_exc=RuntimeError("upstream down (503)"))
    with pytest.raises(HTTPException) as ei:
        ownership_mod._claim_allowed(USER, REPO_KEY)
    assert ei.value.status_code == 503
    assert ei.value.detail["error_code"] == "REPO_CLAIM_PROBE_UNAVAILABLE"
    assert ei.value.detail["retryable"] is True
    assert "权限不足" not in ei.value.detail["message"]


def test_claim_probe_timeout_is_retryable_503(monkeypatch):
    _patch_probe(monkeypatch, login_exc=RuntimeError("upstream timeout (504)"))
    with pytest.raises(HTTPException) as ei:
        ownership_mod._claim_allowed(USER, REPO_KEY)
    assert ei.value.status_code == 503
    assert ei.value.detail["error_code"] == "REPO_CLAIM_PROBE_UNAVAILABLE"
    assert ei.value.detail["retryable"] is True


def test_takeover_probe_rate_limited_is_retryable_not_403(monkeypatch):
    _patch_probe(monkeypatch, login_exc=repo_manager_mod._RateLimitedError("HTTP 429"))
    with pytest.raises(HTTPException) as ei:
        ownership_mod._repo_takeover_override(USER, REPO_KEY)
    assert ei.value.status_code == 429
    assert ei.value.detail["error_code"] == "REPO_CLAIM_PROBE_RATE_LIMITED"
    assert ei.value.detail["retryable"] is True


def test_personal_owner_passes_without_permission_probe(monkeypatch):
    calls = {"perm": 0}

    def _perm(*a, **k):
        calls["perm"] += 1
        return None

    _patch_probe(monkeypatch, login="example-org")
    monkeypatch.setattr(repo_manager_mod, "vcs_user_permission", _perm)
    assert ownership_mod._claim_allowed(USER, REPO_KEY) is True
    assert ownership_mod._repo_takeover_override(USER, REPO_KEY) is True
    assert calls["perm"] == 0


@pytest.mark.parametrize("perm,expected", [
    ({"is_maintainer": True, "role": "admin", "access_level": 50}, True),
    ({"is_maintainer": False, "role": "developer", "access_level": 30}, False),
])
def test_org_space_admin_passes_and_member_is_denied(monkeypatch, perm, expected):
    _patch_probe(monkeypatch, perm=perm)
    assert ownership_mod._claim_allowed(USER, REPO_KEY) is expected
    assert ownership_mod._repo_takeover_override(USER, REPO_KEY) is expected