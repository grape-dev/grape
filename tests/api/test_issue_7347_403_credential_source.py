"""Issue #7347 回归：git-repo 上游 403 按**凭据来源**归因（user / bot）。

生产反馈：chat Agent 读取 Issue 评论 403，提示「机器人账号/令牌对该仓库无读权限」。
chat 会话（`_repo_token`：`agent_type == "chat"` → 用户本人 token）带的是用户本人凭据，
403 只说明本人账号对该仓无权限；此前 403 只置 `TOKEN_PERMISSION_INSUFFICIENT` 并套用
仓库凭据恢复指引，用户去仓库设置配 bot token 也修不好。

本文件锁三件事：
1. 403 × user：detail 带 `credential_source=user` / `provider` / `repo_key` / `endpoint` /
   `upstream_excerpt`，恢复指引指向本人账号的成员/读权限，不出现「机器人」误导；
2. 403 × bot：来源与仓库字段同样带出，恢复指引保持仓库 bot 文案（#6006 不回归）；
3. 无来源标注的 token / 401：字段与文案零变化（#549/#558/#4351/#6006 契约）。
"""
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
    """chat 会话本人凭据 403：字段带出来源/仓库，文案指向本人账号权限。"""
    _wire_upstream(monkeypatch, 403, "UN_KNOW 403 Forbidden - Unauthorized access")
    with pytest.raises(HTTPException) as ei:
        _call(gra._IdentToken("user_pat", _IDENT, "user"))

    detail = ei.value.detail
    assert ei.value.status_code == 403, "上游状态码原样透传（#549/#558）"
    assert detail["error_code"] == "TOKEN_PERMISSION_INSUFFICIENT"  # #4351 契约不变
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
    """仓库 bot 凭据 403：来源/仓库可定位，恢复指引仍是仓库 bot 文案。"""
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
    """无来源标注的 token（普通路径）：不凭空补来源字段，文案仍是 #6006 口径。"""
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
    """401 × user（#4411）不回归：处置仍是重新登录/绑定本人账号。"""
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
    """CS1-18（#7347 复审）：恢复指引只有一条生成路径，前缀统一为用户可见平台名。

    此前 403×user 的 recovery 先由 ``auth_failure_fields`` 生成、又被
    ``user_token_permission_denied_msg`` 覆盖，两条路径各自拼前缀（provider 原文 vs
    平台显示名），日后必然分叉。现在 401/403 的 recovery 一律由
    ``auth_failure_recovery`` 产出，前缀为平台显示名。
    """
    from src.kernel.credential_errors import (
        CredentialFailureLayer, auth_failure_recovery)
    from src.domains.runtime.vcs import token_error as te

    # 设计约束守卫（不是公共契约）：本断言守的是「不得复活并行的第二个文案生成器」，
    # 用户可见的正确性由紧接其后的两条 recovery 逐字等值断言保证；若将来确有别的用途需要
    # 同名函数，改这一条即可。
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
    """Issue #7347 优化：写请求的回落重试以 5xx/超时告终 → 504 + uncertain + request_id。

    首个 403 已经「未被受理」，但重试用的是另一条凭据；它回 5xx/超时说明这次写**可能
    已被上游受理**。若仍透出 403，客户端会以为没落地而重复提交。
    """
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
    """写回落的最坏路径也要能归因：谁的凭据、回落用了什么、该去修哪一个。

    504 的主指引仍是「先回读核对」，恢复指引放独立键，避免把主 action 顶掉。
    """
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
    """读请求不带 uncertain 语义：同样的标记在 GET 上被忽略，仍是原 403。"""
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
