"""PEP 守卫 · 主体映射与 403/503 语义。"""

import pytest
from fastapi import HTTPException

from src.api import authz_pep, authz_pep_guard


def test_subject_mapping_jwt():
    subject, actor, cred = authz_pep_guard.subject_for({"id": 9, "auth_type": "jwt"})
    assert subject == "grape:9" and actor is None and cred["kind"] == "jwt"


def test_subject_mapping_api_key():
    subject, actor, cred = authz_pep_guard.subject_for(
        {"id": 9, "auth_type": "api_key", "api_token_id": 7})
    assert subject == "key:7" and actor is None and cred["kind"] == "key"


def test_subject_mapping_session():
    subject, actor, cred = authz_pep_guard.subject_for(
        {"id": 9, "auth_type": "session_token", "session_key": "t_1"})
    assert subject == "agent:t_1" and actor == "grape:9" and cred["kind"] == "session"


def test_guard_deny_is_403(monkeypatch):
    monkeypatch.setenv("GRAPE_AUTHZ_MODE", "enforce")
    monkeypatch.setattr(authz_pep, "authorize",
                        lambda **kw: (False, {"reason": "EXPLICIT_DENY"}))
    with pytest.raises(HTTPException) as exc:
        authz_pep_guard.guard_repo({"id": 9, "auth_type": "jwt"},
                                   "repo.issue.close", "acme", "A")
    assert exc.value.status_code == 403
    assert exc.value.detail["error_code"] == "PERMISSION_DENIED"
    assert exc.value.detail["reason"] == "EXPLICIT_DENY"
    assert "权限不足" in exc.value.detail["message"]


def test_guard_unavailable_is_503(monkeypatch):
    monkeypatch.setenv("GRAPE_AUTHZ_MODE", "enforce")

    def down(**kwargs):
        raise authz_pep.AuthzUnavailable("connection refused")

    monkeypatch.setattr(authz_pep, "authorize", down)
    with pytest.raises(HTTPException) as exc:
        authz_pep_guard.guard_repo({"id": 9, "auth_type": "jwt"},
                                   "repo.issue.close", "acme", "A")
    assert exc.value.status_code == 503
    assert exc.value.detail["error_code"] == "AUTHZ_UNAVAILABLE"


def test_subject_for_admin_is_separate():
    subject, actor, _ = authz_pep_guard.subject_for({"id": 1, "auth_type": "admin"})
    assert subject == "admin:1"
    assert actor is None


def test_guard_off_does_not_call(monkeypatch):
    monkeypatch.setenv("GRAPE_AUTHZ_MODE", "off")

    def boom(**kwargs):
        raise AssertionError("off 模式不得调 PDP")

    monkeypatch.setattr(authz_pep, "check", boom)
    res = authz_pep_guard.guard_repo({"id": 9, "auth_type": "jwt"},
                                     "repo.issue.close", "acme", "A")
    assert res["mode"] == "off"


def test_guard_uses_org_id_from_repo_fact(monkeypatch):
    """VCS owner 名不是组织 id：必须解析成 org:<uuid> 再判定。"""
    monkeypatch.setenv("GRAPE_AUTHZ_MODE", "enforce")
    monkeypatch.setattr(authz_pep_guard, "_resolve_org_id", lambda owner, repo: "org-uuid")
    seen = {}

    def fake_authorize(**kwargs):
        seen.update(kwargs)
        return True, {"reason": "ALLOW"}

    monkeypatch.setattr(authz_pep, "authorize", fake_authorize)
    authz_pep_guard.guard_repo({"id": 9, "auth_type": "jwt"}, "repo.code.read", "developer_ch", "grape-auth")
    assert seen["scope"] == "org:org-uuid/repo:grape-auth"