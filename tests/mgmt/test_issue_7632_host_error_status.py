
from src.domains.mgmt.user import hosting_repair as HR
import types

import pytest
from fastapi import HTTPException

_USER = {"id": "u-1", "username": "owner-a"}


def _req(q=None, headers=None):
    return types.SimpleNamespace(query_params=q or {}, headers=headers or {})


def _cfg(*, find=None, setup=None):
    return {
        "bot_token": "bot-token",
        "bot_username": "example-bot",
        "find_webhook": find if find is not None else (lambda *a, **kw: None),
        "setup_webhook": setup if setup is not None else (lambda *a, **kw: 1),
        "remove_webhook": lambda *a, **kw: None,
        "webhook_url_suffix": "/webhook/gitcode",
        "db_token_field": "gitcode_webhook_token",
        "db_bot_token_field": "bot_gitcode_token",
        "setup_webhook_kwargs": lambda secret, token, path_b: {},
        "webhook_dialect": "",
    }


def _patch_repair(monkeypatch, *, find=None, setup=None):
    from src.domains.mgmt.routes import repos as R
    cfg = _cfg(find=find, setup=setup)
    monkeypatch.setattr("src.domains.mgmt.repo_key_resolve.resolve_repo_key",
                        lambda full, provider="": ("gitcode:o/r", []))
    monkeypatch.setattr("src.domains.mgmt.user.db.resolve_managed_repo_key",
                        lambda o, r: "gitcode:o/r")
    monkeypatch.setattr("src.api.deps.check_repo_access", lambda *a, **kw: None)
    monkeypatch.setattr("src.api.deps.check_repo_write_access", lambda *a, **kw: None)
    monkeypatch.setattr("src.domains.mgmt.user.db.managed_repo_exists", lambda rk: True)
    monkeypatch.setattr("src.domains.mgmt.user.db.get_managed_repo_owner_row_strict",
                        lambda rk: {})
    monkeypatch.setattr(R, "_claim_allowed", lambda user, repo_key: True)
    monkeypatch.setattr(HR, "can_repair_hosting", lambda *a, **k: {
        "allowed": True, "allowed_actions": ["repair"],
        "reason_code": "HOST_SELF", "retryable": False,
        "required_action": ""})
    monkeypatch.setattr(R, "get_user_token_for", lambda *a, **kw: "owner-token")
    monkeypatch.setattr("src.domains.mgmt.user.db.get_webhook_url",
                        lambda: "https://grape.example.com")
    monkeypatch.setattr("src.domains.mgmt.user.db._rebuild_webhook_url_for_provider",
                        lambda url, prov: f"{url}/webhook/{prov}")
    monkeypatch.setattr("src.domains.mgmt.user.db.set_host_status", lambda *a, **kw: None)
    monkeypatch.setattr("src.domains.mgmt.user.db.upsert_host_status", lambda *a, **kw: None)
    monkeypatch.setattr(R, "_host_status_marker", lambda *a, **kw: (lambda *x, **y: None))
    monkeypatch.setattr("src.domains.mgmt.user.repo_manager.get_hosting_provider_config",
                        lambda p: cfg)
    monkeypatch.setattr("src.domains.mgmt.user.repo_manager.bot_is_maintainer",
                        lambda *a, **kw: True)
    monkeypatch.setattr("src.domains.mgmt.user.repo_manager.ensure_bot_maintainer",
                        lambda *a, **kw: {"ok": True, "access_level": 40})
    monkeypatch.setattr("src.domains.mgmt.user.db.update_managed_repo_bot_username",
                        lambda *a, **kw: True)
    monkeypatch.setattr("src.domains.mgmt.user.db.set_repo_bot_credential_encrypted",
                        lambda *a, **kw: True)
    return R


def test_host_failure_is_not_folded_into_200(monkeypatch):
    from src.domains.mgmt.routes import repos as R
    from src.domains.mgmt.routes.repos import RepoAction

    def _conflict(*a, **kw):
        raise HTTPException(403, detail={"code": 403,
                                         "error_code": "REPO_HOSTED_BY_OTHER",
                                         "message": "该仓库已由他人托管",
                                         "repo_key": "gitcode:a/b"})

    assert not hasattr(R, "_error_body_contract"), "兼容层不应存在"
    monkeypatch.setattr(R, "_host_owner_conflict", _conflict)
    monkeypatch.setattr("src.domains.mgmt.user.db.get_webhook_url",
                        lambda: "https://grape.example.com")
    with pytest.raises(HTTPException) as ei:
        R.host_repo(body=RepoAction(full_name="a/b"), user=_USER,
                    request=_req(), provider="gitcode")
    assert ei.value.status_code == 403
    assert ei.value.detail["error_code"] == "REPO_HOSTED_BY_OTHER"


def test_repair_access_check_403(monkeypatch):
    from src.domains.mgmt.routes import repos as R

    def _raise403(*a, **kw):
        raise HTTPException(403, detail={"code": 403,
                                         "error_code": "REPO_HOSTED_BY_OTHER",
                                         "message": "该仓库已由他人托管"})

    monkeypatch.setattr(R, "get_user_token_for", lambda *a, **kw: "tok")
    monkeypatch.setattr("src.api.deps.check_repo_write_access", _raise403)
    monkeypatch.setattr("src.domains.mgmt.user.db.managed_repo_exists", lambda rk: True)
    with pytest.raises(HTTPException) as ei:
        R.repair_host("a", "b", provider="gitcode", user=_USER)
    assert ei.value.status_code == 403
    assert ei.value.detail["error_code"] == "REPO_HOSTED_BY_OTHER"


def test_repair_query_webhook_failure_is_502(monkeypatch):
    def _find(*a, **kw):
        raise RuntimeError("GitCode API GET .../hooks failed (500): boom")

    R = _patch_repair(monkeypatch, find=_find)
    with pytest.raises(HTTPException) as ei:
        R.repair_host("o", "r", provider="gitcode", user=_USER)
    det = ei.value.detail
    assert ei.value.status_code == 502, "失败不得折成 200；上游不可用固定 502"
    assert det.get("error_code") == "upstream_unavailable", det
    assert det.get("host_status") == "webhook_missing", det
    assert det.get("step") == "query_webhook", det
    assert det.get("message"), det


def test_repair_create_webhook_failure_is_502(monkeypatch):
    def _setup(*a, **kw):
        raise RuntimeError("GitCode API POST .../hooks failed (500): boom")

    R = _patch_repair(monkeypatch, find=lambda *a, **kw: None, setup=_setup)
    with pytest.raises(HTTPException) as ei:
        R.repair_host("o", "r", provider="gitcode", user=_USER)
    det = ei.value.detail
    assert ei.value.status_code == 502
    assert det.get("error_code") == "upstream_unavailable", det
    assert det.get("step") == "create_webhook", det
    assert det.get("host_status") == "webhook_missing"
    assert "missing" in det and "message" in det


def test_repair_still_no_hook_is_502(monkeypatch):
    R = _patch_repair(monkeypatch, find=lambda *a, **kw: None,
                      setup=lambda *a, **kw: 0)
    with pytest.raises(HTTPException) as ei:
        R.repair_host("o", "r", provider="gitcode", user=_USER)
    assert ei.value.status_code == 502
    assert ei.value.detail.get("error_code") == "webhook_failed", ei.value.detail
    assert ei.value.detail.get("step") == "create_webhook"


def test_repair_webhook_mismatch_is_409(monkeypatch):
    from src.domains.mgmt.routes import repos as R
    _patch_repair(monkeypatch, find=lambda *a, **kw: 42)
    monkeypatch.setattr(R, "resolve_webhook_reuse",
                        lambda *a, **kw: {"action": "error", "hook_id": 42,
                                          "secret": "sec-x", "reason": "mismatch"})
    with pytest.raises(HTTPException) as ei:
        R.repair_host("o", "r", provider="gitcode", user=_USER)
    assert ei.value.status_code == 409, "状态冲突固定 409"
    assert ei.value.detail.get("error_code") == "webhook_mismatch"
    assert ei.value.detail.get("host_status") == "webhook_mismatch"


def test_repair_rate_limited_is_429(monkeypatch):
    from src.domains.mgmt.user.repo_manager import _PermissionProbeError

    def _find(*a, **kw):
        raise _PermissionProbeError("GitCode API rate limited: HTTP 429 Too Many Requests")

    R = _patch_repair(monkeypatch, find=_find)
    with pytest.raises(HTTPException) as ei:
        R.repair_host("o", "r", provider="gitcode", user=_USER)
    assert ei.value.status_code == 429, ei.value.detail
    assert ei.value.detail.get("error_code") == "rate_limited", ei.value.detail
