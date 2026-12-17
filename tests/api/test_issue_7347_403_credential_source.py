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
