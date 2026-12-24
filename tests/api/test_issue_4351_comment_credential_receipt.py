from __future__ import annotations

import inspect

import pytest
from fastapi import HTTPException

import src.api.git_repo_api as gra
from src.domains.mgmt.user.repo_manager import UpstreamAPIError

_P = "gitee"
_REPO = "grape-dsh"
_USER = {"id": 7, "username": "bob", "auth_type": "session_token", "agent_type": "issue"}


def _wire_empty_chain(monkeypatch, source="none"):
    mod = gra._provider_module(_P)
    monkeypatch.setattr(mod, "bot_token", lambda repo_key: "")
    monkeypatch.setattr(mod, "user_token", lambda username, user_id: "")
    monkeypatch.setattr("src.kernel.token_service.get_bot_identity_token", lambda repo_key: "")
    from src.domains.mgmt import public as mgmt_public
    monkeypatch.setattr(mgmt_public, "global_bot_token_source", lambda provider: source)


def test_missing_credential_returns_attributable_424(monkeypatch):
    _wire_empty_chain(monkeypatch)
    with pytest.raises(HTTPException) as ei:
        gra._repo_token("grape-dev", _REPO, _USER, _P)
    exc = ei.value
    assert exc.status_code == 424, f"缺凭据应是 424（可判定），实际 {exc.status_code}"
    assert exc.detail["error_code"] == "CREDENTIAL_NOT_CONFIGURED"
    assert exc.detail["code"] == 424
    assert exc.detail["credential_source"] == "none"
    assert exc.detail["provider"] == _P and exc.detail["repo_key"] == f"{_P}:grape-dev/{_REPO}"
    assert "global_bot_gitee_token" in exc.detail["message"]


def test_missing_credential_reports_configured_source(monkeypatch):
    _wire_empty_chain(monkeypatch, source="platform_row_undecryptable")
    with pytest.raises(HTTPException) as ei:
        gra._repo_token("grape-dev", _REPO, _USER, _P)
    assert ei.value.status_code == 424
    assert ei.value.detail["credential_source"] == "platform_row_undecryptable"


def test_resolver_exception_keeps_502_with_own_code(monkeypatch):
    _wire_empty_chain(monkeypatch)

    def _boom(repo_key):
        raise RuntimeError("port unbound")

    monkeypatch.setattr("src.kernel.token_service.get_bot_identity_token", _boom)
    with pytest.raises(HTTPException) as ei:
        gra._repo_token("grape-dev", _REPO, _USER, _P)
    exc = ei.value
    assert exc.status_code == 502
    assert exc.detail["error_code"] == "CREDENTIAL_RESOLVE_FAILED"
    assert "RuntimeError" in exc.detail["message"]


def test_upstream_403_marks_permission_denied(monkeypatch):
    mod = gra._provider_module(_P)

    def _deny(method, url, token, body=None):
        raise UpstreamAPIError(method, url, 403, "insufficient scope", provider="Gitee")

    monkeypatch.setattr(mod, "request", _deny)
    with pytest.raises(HTTPException) as ei:
        gra._vcs_req(_P, "POST", "https://gitee.com/api/v5/repos/a/b/issues/1/comments", "t",
                     {"body": "hi"})
    exc = ei.value
    assert exc.status_code == 403, "上游状态码必须原样透传（#549/#558 契约）"
    assert exc.detail["error_code"] == "TOKEN_PERMISSION_INSUFFICIENT"


def test_upstream_404_keeps_plain_passthrough(monkeypatch):
    mod = gra._provider_module(_P)

    def _gone(method, url, token, body=None):
        raise UpstreamAPIError(method, url, 404, "Not Found", provider="Gitee")

    monkeypatch.setattr(mod, "request", _gone)
    with pytest.raises(HTTPException) as ei:
        gra._vcs_req(_P, "POST", "https://gitee.com/api/v5/repos/a/b/issues/1/comments", "t",
                     {"body": "hi"})
    assert ei.value.status_code == 404
    assert "error_code" not in ei.value.detail


def test_upstream_404_keeps_case_mismatch_hint(monkeypatch):
    mod = gra._provider_module(_P)

    def _gone(method, url, token, body=None):
        raise UpstreamAPIError(method, url, 404, "Not Found", provider="Gitee")

    monkeypatch.setattr(mod, "request", _gone)
    monkeypatch.setattr(gra, "_repo_case_mismatch_hint", lambda: "仓登记写法为 A/B")
    with pytest.raises(HTTPException) as ei:
        gra._vcs_req(_P, "GET", "https://gitee.com/api/v5/repos/a/b", "t")
    exc = ei.value
    assert exc.status_code == 404
    assert "仓登记写法为 A/B" in exc.detail["message"], exc.detail


@pytest.mark.parametrize("endpoint", ["create_issue_comment", "create_pull_comment"])
def test_comment_write_endpoints_use_attributable_resolver(endpoint):
    src = inspect.getsource(getattr(gra, endpoint))
    assert "_repo_token(" in src, f"{endpoint} 未接统一凭据解析，失败将不可归因"
