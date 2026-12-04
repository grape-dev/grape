"""托管身份分词回归测试（owner 令牌 vs bot 令牌）。

回归背景（1f20d90f4）：托管入口把凭据解析器命中的令牌当作仓库所有者令牌，
命中 `source=global`（全局 bot）时：

- `add_collaborator(bot_token, ...)` 用 bot 自己的令牌邀请自己 → 上游 403/500；
- 路径 B 降级 `webhook_token = bot_token` → 建 webhook 仍 403；
- 外层 catch-all 把真因折成 502「托管服务暂时不可用」。

本文件锁定三件事：
1. `resolve_owner_token` 的边界（bot 令牌永不被认作 owner 令牌）；
2. `repos.host_repo` 的接线（邀请/路径 B/预检都用 owner 令牌，rc 跳过全局 bot 邀请）；
3. 失败文案不再吞错（403 显示权限提示，5xx 保留平台不可用）。
"""
import os
import re

import pytest

from src.domains.mgmt.routes import _host_identity
from src.domains.mgmt.routes import repos


# ===========================================================================
# 1. 纯函数：resolve_owner_token
# ===========================================================================

class TestResolveOwnerToken:
    def test_prefers_explicit_user_token(self):
        assert _host_identity.resolve_owner_token("USER", "global", "BOT") == "USER"

    def test_global_bot_token_is_never_owner_token(self):
        """回归核心：解析器命中 global 时不得把 bot 令牌当 owner 令牌。"""
        assert _host_identity.resolve_owner_token("", "global", "BOT") == ""

    def test_rc_bot_token_used_as_repo_scoped_identity(self):
        """rc（仓库级绑定 bot，绑定接口已校验）是仓库授权身份，可用于 owner 侧动作；
        但它只在本仓库有效，替换不了用户令牌的语义（用户令牌优先）。"""
        assert _host_identity.resolve_owner_token("", "rc", "BOT") == "BOT"
        assert _host_identity.resolve_owner_token("USER", "rc", "BOT") == "USER"

    def test_user_layer_credential_counts_as_owner(self):
        """解析器回落到用户身份层时，该令牌本身就是所有者令牌。"""
        assert _host_identity.resolve_owner_token("", "user", "USER2") == "USER2"

    def test_unknown_source_and_empty_inputs(self):
        assert _host_identity.resolve_owner_token("", "", "") == ""
        assert _host_identity.resolve_owner_token(None, None, None) == ""

    def test_strips_whitespace(self):
        assert _host_identity.resolve_owner_token("  USER  ", "global", "BOT") == "USER"


# ===========================================================================
# 2. 接线：host_repo 内的令牌使用
# ===========================================================================

_REPOS_SRC_PATH = os.path.join(
    os.path.dirname(__file__), "..", "..", "src", "domains", "mgmt", "routes", "repos.py")


def _repos_source() -> str:
    with open(_REPOS_SRC_PATH, encoding="utf-8") as f:
        return f.read()


def _host_repo_body(src: str) -> str:
    """截取 host_repo 函数体（从 def 到下一个顶层 def），避免误配其它端点。"""
    start = src.index("def host_repo(")
    rest = src[start:]
    nxt = re.search(r"\n@router\.|\ndef [a-z_]+\(.*\).*:\n", rest[10:])
    return rest[: nxt.start() + 10] if nxt else rest


class TestHostRepoWiring:
    def test_invite_uses_owner_token(self):
        body = _host_repo_body(_repos_source())
        assert "add_collaborator(_owner_token, owner, repo_name, global_bot_username" in body

    def test_invite_never_uses_resolver_bot_token(self):
        body = _host_repo_body(_repos_source())
        assert "add_collaborator(api_token" not in body

    def test_path_b_fallbacks_use_owner_token(self):
        body = _host_repo_body(_repos_source())
        assert "webhook_token = api_token" not in body
        # 初始路径 B + 四处降级，全部走同一 owner 令牌出口
        assert body.count("webhook_token = _path_b_owner_token()") == 5

    def test_rc_source_skips_global_bot_invite(self):
        body = _host_repo_body(_repos_source())
        assert 'if _vcs_source == "rc":' in body
        assert "skip global bot invite" in body

    def test_precheck_uses_owner_token(self):
        body = _host_repo_body(_repos_source())
        assert "_gitlab_host_precheck(provider, owner, repo_name, _owner_token)" in body
        assert "_v5_host_precheck(provider, owner, repo_name, _owner_token, user, _fail_record)" in body

    def test_owner_token_derived_from_identity_module(self):
        body = _host_repo_body(_repos_source())
        assert "resolve_owner_token(_legacy_user_token, _cred_source, api_token)" in body

    def test_path_b_missing_owner_token_fails_structured(self):
        """路径 B 缺 owner 令牌必须显式 401，不得回落 bot 令牌。"""
        body = _host_repo_body(_repos_source())
        assert 'error_code": "TOKEN_NOT_BOUND"' in body
        assert "owner_token" in body

    def test_github_invite_uses_owner_token(self):
        body = _host_repo_body(_repos_source())
        assert "_try_github_bot_collaborator(api_token" not in body
        assert "_try_github_bot_collaborator(_owner_token" in body


# ===========================================================================
# 3. 文案不再吞错
# ===========================================================================

class TestHostFailureMessage:
    def test_classify_403_is_permission_denied(self):
        err = RuntimeError("GitCode API PUT https://gitcode.com/api/v5/x failed (403): {json}")
        assert repos._classify_host_error(err) == "permission_denied"

    def test_classify_500_is_upstream_unavailable(self):
        err = RuntimeError("GitCode API PUT https://gitcode.com/api/v5/x failed (500): {json}")
        assert repos._classify_host_error(err) == "upstream_unavailable"

    def test_permission_message_is_actionable(self):
        assert "权限不足" in repos._host_error_text("permission_denied")

    # 复审 CS8-03：删除基于 inspect.getsource 的子串断言（重构即假红）。
    # 错误分层的行为由下面 test_host_failure_exception_layers_permission_vs_transient 覆盖。

    def test_host_failure_exception_layers_permission_vs_transient(self):
        from fastapi import HTTPException

        perm = RuntimeError("GitCode API POST https://gitcode.com/api/v5/x/hooks failed (403): {}")
        err = repos._host_failure_exception("host_setup", perm, "permission_denied")
        assert isinstance(err, HTTPException)
        assert err.status_code == 403
        assert err.detail.get("retryable") is False

        transient = RuntimeError("GitCode API GET https://gitcode.com/api/v5/x failed (502): {}")
        err2 = repos._host_failure_exception("host_setup", transient, "upstream_unavailable")
        assert err2.status_code == 502
        assert err2.detail.get("retryable") is True
