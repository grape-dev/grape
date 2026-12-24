from __future__ import annotations

import pytest
from fastapi import HTTPException

import src.api.git_repo_api as gra
from src.domains.mgmt.user.repo_manager import UpstreamAPIError

_P = "gitee"
_OWNER, _REPO = "grape-dev", "private"
_USER = {"id": 7, "username": "bob", "auth_type": "session_token",
         "agent_type": "issue", "repo_key": "gitee:grape-dev/private",
         "session_key": "worker:t-demo"}


def _wire_upstream(monkeypatch, status: int, message: str):
    mod = gra._provider_module(_P)

    def _boom(method, url, token, body=None):
        raise UpstreamAPIError(method, url, status, message, provider="Gitee")

    monkeypatch.setattr(mod, "request", _boom)


def _call_vcs_req(**kwargs):
    return gra._vcs_req(_P, "GET", "https://gitee.com/api/v5/repos/a/b/issues", "t",
                        **kwargs)



def test_bare_403_attributed_to_token_resolve(monkeypatch):
    _wire_upstream(monkeypatch, 403, "UN_KNOW 403 Forbidden - Unauthorized access")
    with pytest.raises(HTTPException) as ei:
        _call_vcs_req()
    detail = ei.value.detail
    assert ei.value.status_code == 403, "上游状态码原样透传（#549/#558）"
    assert detail["error_code"] == "TOKEN_PERMISSION_INSUFFICIENT"
    assert detail["failure_layer"] == "token_resolve"
    assert detail["failure_category"] == "auth_failure"
    assert detail["recovery"], "失败层必须给可执行恢复指引"
    assert detail["message"].startswith("[token_resolve] "), "裸报文不得无归因透出"
    assert "UN_KNOW 403 Forbidden - Unauthorized access" in detail["message"]


def test_credential_channel_403_attributed_to_vcs_proxy(monkeypatch):
    _wire_upstream(monkeypatch, 403, "CH.00000403 apig token has not permission")
    with pytest.raises(HTTPException) as ei:
        _call_vcs_req()
    assert ei.value.detail["failure_layer"] == "vcs_proxy"


def test_repo_permission_403_attributed_to_repo_scope(monkeypatch):
    _wire_upstream(monkeypatch, 403, "insufficient scope for this repository")
    with pytest.raises(HTTPException) as ei:
        _call_vcs_req()
    assert ei.value.detail["failure_layer"] == "repo_scope"


def test_upstream_401_attributed_to_token_resolve(monkeypatch):
    _wire_upstream(monkeypatch, 401, "token expired, please refresh")
    with pytest.raises(HTTPException) as ei:
        _call_vcs_req()
    assert ei.value.status_code == 401
    assert ei.value.detail["error_code"] == "TOKEN_PERMISSION_INSUFFICIENT"
    assert ei.value.detail["failure_layer"] == "token_resolve"


def test_upstream_404_not_attributed_as_auth(monkeypatch):
    _wire_upstream(monkeypatch, 404, "Not Found")
    with pytest.raises(HTTPException) as ei:
        _call_vcs_req()
    assert ei.value.status_code == 404
    assert "failure_layer" not in ei.value.detail



def _req(method: str, path: str):
    from starlette.requests import Request
    return Request({"type": "http", "method": method, "path": path,
                    "raw_path": path.encode(), "query_string": b"",
                    "headers": [], "scheme": "http", "server": ("test", 80)})


def test_read_scope_denied_reports_repo_scope(monkeypatch):
    monkeypatch.setattr(gra, "_audit_takeover_write", lambda *a, **k: None)
    user = {"id": 7, "auth_type": "unknown_type", "token_type": "unknown_type",
            "session_key": "worker:t-demo"}
    with pytest.raises(HTTPException) as ei:
        gra._deny_takeover_mutations(_req("GET", "/api/git-repo/a/b/issues"), user)
    detail = ei.value.detail
    assert detail["error_code"] == "repo_scope_denied"
    assert detail["failure_layer"] == "repo_scope"


def test_governance_denied_reports_repo_scope(monkeypatch):
    monkeypatch.setattr(gra, "_audit_takeover_write", lambda *a, **k: None)
    user = {"id": 7, "auth_type": "unknown_type", "token_type": "unknown_type",
            "session_key": "worker:t-demo"}
    with pytest.raises(HTTPException) as ei:
        gra._deny_takeover_mutations(_req("PUT", "/api/git-repo/a/b/pulls/1/merge"), user)
    detail = ei.value.detail
    assert detail["error_code"] == "takeover_governance_denied"
    assert detail["failure_layer"] == "repo_scope"


def test_session_repo_scope_deny_detail_reports_repo_scope():
    from src.api.session_repo_scope import REASON_REPO_OUT_OF_SCOPE, _deny_detail
    detail = _deny_detail(
        {"session_key": "worker:t-demo"}, "gitee:a/b", "read",
        {"session_repo": "gitee:a/b", "linked": [], "scene_id": "s1"},
        REASON_REPO_OUT_OF_SCOPE)
    assert detail["failure_layer"] == "repo_scope"
    assert detail["recovery"]



def test_path_b_falls_back_to_owner_pat_not_global_bot(monkeypatch):
    mod = gra._provider_module(_P)
    monkeypatch.setattr("src.kernel.token_service.get_bot_identity_token",
                        lambda repo_key: "")
    monkeypatch.setattr(mod, "bot_token", lambda repo_key: "OWNER_PAT")
    monkeypatch.setattr(gra, "_audit_bot_credential", lambda *a, **k: None)

    tok = gra._repo_token(_OWNER, _REPO, dict(_USER), _P)
    assert str(tok) == "OWNER_PAT"
    assert tok.ident == f"{_P}:{_OWNER}/{_REPO}"


def test_path_b_with_repo_level_bot_row_keeps_bot_identity(monkeypatch):
    mod = gra._provider_module(_P)
    monkeypatch.setattr("src.kernel.token_service.get_bot_identity_token",
                        lambda repo_key: "RC_BOT_TOKEN")
    monkeypatch.setattr(mod, "bot_token", lambda repo_key: "OWNER_PAT")
    monkeypatch.setattr(gra, "_audit_bot_credential", lambda *a, **k: None)

    tok = gra._repo_token(_OWNER, _REPO, dict(_USER), _P)
    assert str(tok) == "RC_BOT_TOKEN"



def test_generic_forbidden_403_not_misread_as_repo_scope():
    from src.kernel.credential_errors import classify_failure_layer

    assert classify_failure_layer(403, "Forbidden") == "token_resolve"
    assert classify_failure_layer(403, "403 Forbidden") == "token_resolve"
    assert classify_failure_layer(403, "Access forbidden") == "token_resolve"


def test_explicit_scope_rejection_still_repo_scope():
    from src.kernel.credential_errors import classify_failure_layer

    for text in ("insufficient scope for this repository", "out of scope",
                 "linked repo not granted", "capability repo:write missing"):
        assert classify_failure_layer(403, text) == "repo_scope", text
