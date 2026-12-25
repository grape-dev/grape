from __future__ import annotations

import pytest
from fastapi import HTTPException

import src.api.git_repo_api as gra
from src.domains.mgmt.user.repo_manager import UpstreamAPIError

_P = "gitee"
_IDENT = f"{_P}:grape-dev/private"
_URL = "https://gitee.com/api/v5/repos/grape-dev/private/issues/1/comments?page=1"


def _wire_upstream(monkeypatch, status: int, message: str):
    mod = gra._provider_module(_P)

    def _boom(method, url, token, body=None):
        raise UpstreamAPIError(method, url, status, message, provider="Gitee")

    monkeypatch.setattr(mod, "request", _boom)


def _call(token):
    return gra._vcs_req(_P, "GET", _URL, token)


def test_403_user_credential_attributes_source_and_never_blames_bot(monkeypatch):
    _wire_upstream(monkeypatch, 403, "UN_KNOW 403 Forbidden - Unauthorized access")
    with pytest.raises(HTTPException) as ei:
        _call(gra._IdentToken("user_pat", _IDENT, "user"))

    detail = ei.value.detail
    assert ei.value.status_code == 403, "上游状态码原样透传（#549/#558）"
    assert detail["error_code"] == "TOKEN_PERMISSION_INSUFFICIENT"
    assert detail["credential_source"] == "user"
    assert detail["provider"] == _P
    assert detail["repo_key"] == _IDENT
    assert detail["endpoint"] == _URL.split("?", 1)[0], "端点必须剥 query"
    assert detail["upstream_excerpt"] == "UN_KNOW 403 Forbidden - Unauthorized access"
    assert detail["failure_layer"] == "token_resolve"
    assert "UN_KNOW 403 Forbidden - Unauthorized access" in detail["message"]
    assert "本人" in detail["recovery"] and "机器人" not in detail["recovery"]
    assert "机器人" not in detail["message"], "用户凭据 403 不得说成机器人令牌无读权限"


def test_403_bot_credential_keeps_repo_bot_recovery(monkeypatch):
    _wire_upstream(monkeypatch, 403, "Forbidden")
    with pytest.raises(HTTPException) as ei:
        _call(gra._IdentToken("bot_pat", _IDENT, "bot"))

    detail = ei.value.detail
    assert detail["error_code"] == "TOKEN_PERMISSION_INSUFFICIENT"
    assert detail["credential_source"] == "bot"
    assert detail["provider"] == _P
    assert detail["repo_key"] == _IDENT
    assert detail["upstream_excerpt"] == "Forbidden"
    assert "机器人账号/令牌" in detail["recovery"], "bot 侧保持 #6006 仓库凭据文案"


def test_403_without_credential_source_unchanged(monkeypatch):
    _wire_upstream(monkeypatch, 403, "UN_KNOW 403 Forbidden - Unauthorized access")
    with pytest.raises(HTTPException) as ei:
        _call("plain_token")

    detail = ei.value.detail
    assert detail["error_code"] == "TOKEN_PERMISSION_INSUFFICIENT"
    assert "credential_source" not in detail
    assert "repo_key" not in detail
    assert detail["failure_layer"] == "token_resolve"
    assert detail["message"].startswith("[token_resolve] ")


def test_401_user_credential_keeps_login_recovery(monkeypatch):
    _wire_upstream(monkeypatch, 401, "Bad credentials")
    with pytest.raises(HTTPException) as ei:
        _call(gra._IdentToken("user_pat", _IDENT, "user"))

    detail = ei.value.detail
    assert ei.value.status_code == 401
    assert detail["credential_source"] == "user"
    assert detail["recovery"] == detail["message"]
    assert "登录已失效" in detail["message"]
    assert "无读权限" not in detail["message"], "401 是登录失效，不是权限不足"


def test_recovery_has_single_generator_and_display_prefix(monkeypatch):
    from src.kernel.credential_errors import (
        CredentialFailureLayer, auth_failure_recovery)
    from src.domains.runtime.vcs import token_error as te

    assert not hasattr(te, "user_token_permission_denied_msg"), \
        "并行的第二个文案生成器必须删掉，避免两处口径分叉"

    _wire_upstream(monkeypatch, 403, "UN_KNOW 403 Forbidden - Unauthorized access")
    with pytest.raises(HTTPException) as ei:
        _call(gra._IdentToken("user_pat", _IDENT, "user"))
    user_detail = ei.value.detail
    assert user_detail["recovery"] == auth_failure_recovery(
        CredentialFailureLayer.TOKEN_RESOLVE.value, "Gitee", credential_source="user")

    _wire_upstream(monkeypatch, 403, "403 Forbidden - Unauthorized access")
    with pytest.raises(HTTPException) as ei2:
        _call(gra._IdentToken("bot_tok", _IDENT, "bot"))
    bot_detail = ei2.value.detail
    assert bot_detail["recovery"] == auth_failure_recovery(
        CredentialFailureLayer.TOKEN_RESOLVE.value, "Gitee")
    assert bot_detail["recovery"].startswith("Gitee: "), \
        "前缀必须是平台显示名，不是 provider 原文（gitee:）"


def test_write_fallback_retry_uncertain_maps_to_504(monkeypatch):
    mod = gra._provider_module(_P)

    def _boom(method, url, token, body=None):
        err = UpstreamAPIError(method, url, 403,
                               "UN_KNOW 403 Forbidden - Unauthorized access", provider="Gitee")
        err.retry_uncertain = True
        err.retry_error = "UpstreamAPIError"
        err.retry_status = 500
        raise err

    monkeypatch.setattr(mod, "request", _boom)
    with pytest.raises(HTTPException) as ei:
        gra._vcs_req(_P, "POST", "https://gitee.com/api/v5/repos/grape-dev/private/labels", "tok")

    assert ei.value.status_code == 504
    detail = ei.value.detail
    assert detail["uncertain"] is True
    assert detail["fallback_retried"] is True
    assert detail["fallback_retry_status"] == 500
    assert "request_id" in detail
    assert "回读核对" in detail["message"]


def test_write_fallback_uncertain_carries_credential_attribution(monkeypatch):
    mod = gra._provider_module(_P)

    def _boom(method, url, token, body=None):
        err = UpstreamAPIError(method, url, 403,
                               "UN_KNOW 403 Forbidden - Unauthorized access", provider="Gitee")
        err.retry_uncertain = True
        err.retry_status = 502
        raise err

    monkeypatch.setattr(mod, "request", _boom)
    with pytest.raises(HTTPException) as ei:
        gra._vcs_req(_P, "POST", "https://gitee.com/api/v5/repos/grape-dev/private/labels",
                     gra._IdentToken("user_pat", _IDENT, "user"))

    detail = ei.value.detail
    assert ei.value.status_code == 504
    assert detail["credential_source"] == "user"
    assert detail["credential_used"] == "oauth"
    assert detail["repo_key"] == _IDENT
    assert detail["provider"] == "gitee"
    assert detail["fallback_recovery"], "写回落 504 必须带可执行的凭据恢复指引"
    assert "回读核对" in detail["message"]


def test_read_with_retry_uncertain_flag_keeps_403(monkeypatch):
    mod = gra._provider_module(_P)

    def _boom(method, url, token, body=None):
        err = UpstreamAPIError(method, url, 403,
                               "UN_KNOW 403 Forbidden - Unauthorized access", provider="Gitee")
        err.retry_uncertain = True
        err.retry_status = 500
        raise err

    monkeypatch.setattr(mod, "request", _boom)
    with pytest.raises(HTTPException) as ei:
        gra._vcs_req(_P, "GET", _URL, "tok")
    assert ei.value.status_code == 403
