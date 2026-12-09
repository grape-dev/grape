"""Issue #6006 回归：VCS(git-repo) 401/403 的失败层归因 + 路径 B 凭据回落。

生产反馈（后台 id 24312，workspace repo ``<workspace-id>/<repo>``）：同一会话内
``git-repo repo/tree/pulls/issues/comments`` **全部** 403 ``UN_KNOW 403 Forbidden -
Unauthorized access``，平台端点正常，且 403 不含失败层，无法判断换凭据、改作用域
还是查代理。

本文件锁四件事：
1. 裸上游 403 → ``failure_layer=token_resolve``（已解析凭据被上游拒绝），原文保留为子串；
2. 通道类（``CH.00000403`` / ``apig token``）→ ``vcs_proxy``；
3. 仓库权限类 → ``repo_scope``；401 → ``token_resolve``；404 零变化（#4351/#4992 契约）；
4. 路径 B（用户私仓）无仓库级 bot 行时，``_repo_token`` 回落归属者 PAT，绝不用全局 bot。
"""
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
    """让 provider 的 request 抛指定上游错误。"""
    mod = gra._provider_module(_P)

    def _boom(method, url, token, body=None):
        raise UpstreamAPIError(method, url, status, message, provider="Gitee")

    monkeypatch.setattr(mod, "request", _boom)


def _call_vcs_req(**kwargs):
    return gra._vcs_req(_P, "GET", "https://gitee.com/api/v5/repos/a/b/issues", "t",
                        **kwargs)


# ---------- ① 401 / 403 失败层三档 ----------

def test_bare_403_attributed_to_token_resolve(monkeypatch):
    """裸 ``UN_KNOW 403``（未指明失败层）→ token_resolve + 可执行恢复指引。"""
    _wire_upstream(monkeypatch, 403, "UN_KNOW 403 Forbidden - Unauthorized access")
    with pytest.raises(HTTPException) as ei:
        _call_vcs_req()
    detail = ei.value.detail
    assert ei.value.status_code == 403, "上游状态码原样透传（#549/#558）"
    assert detail["error_code"] == "TOKEN_PERMISSION_INSUFFICIENT"  # #4351 契约不变
    assert detail["failure_layer"] == "token_resolve"
    assert detail["failure_category"] == "auth_failure"
    assert detail["recovery"], "失败层必须给可执行恢复指引"
    assert detail["message"].startswith("[token_resolve] "), "裸报文不得无归因透出"
    assert "UN_KNOW 403 Forbidden - Unauthorized access" in detail["message"]


def test_credential_channel_403_attributed_to_vcs_proxy(monkeypatch):
    """APIG 网关按凭据类型拒绝（``CH.00000403``）→ vcs_proxy。"""
    _wire_upstream(monkeypatch, 403, "CH.00000403 apig token has not permission")
    with pytest.raises(HTTPException) as ei:
        _call_vcs_req()
    assert ei.value.detail["failure_layer"] == "vcs_proxy"


def test_repo_permission_403_attributed_to_repo_scope(monkeypatch):
    """明确的仓库权限拒绝 → repo_scope。"""
    _wire_upstream(monkeypatch, 403, "insufficient scope for this repository")
    with pytest.raises(HTTPException) as ei:
        _call_vcs_req()
    assert ei.value.detail["failure_layer"] == "repo_scope"


def test_upstream_401_attributed_to_token_resolve(monkeypatch):
    """401（凭据失效/吊销）→ token_resolve，状态码原样。"""
    _wire_upstream(monkeypatch, 401, "token expired, please refresh")
    with pytest.raises(HTTPException) as ei:
        _call_vcs_req()
    assert ei.value.status_code == 401
    assert ei.value.detail["error_code"] == "TOKEN_PERMISSION_INSUFFICIENT"
    assert ei.value.detail["failure_layer"] == "token_resolve"


def test_upstream_404_not_attributed_as_auth(monkeypatch):
    """404 不属鉴权失败归因面：不新增 failure_layer（#4351 契约不回归）。"""
    _wire_upstream(monkeypatch, 404, "Not Found")
    with pytest.raises(HTTPException) as ei:
        _call_vcs_req()
    assert ei.value.status_code == 404
    assert "failure_layer" not in ei.value.detail


# ---------- ② 作用域 / 治理拒绝的失败层 ----------

def _req(method: str, path: str):
    from starlette.requests import Request
    return Request({"type": "http", "method": method, "path": path,
                    "raw_path": path.encode(), "query_string": b"",
                    "headers": [], "scheme": "http", "server": ("test", 80)})


def test_read_scope_denied_reports_repo_scope(monkeypatch):
    """会话 token 缺少 repo:read → 403 + failure_layer=repo_scope。"""
    monkeypatch.setattr(gra, "_audit_takeover_write", lambda *a, **k: None)
    # 未知 auth_type：capabilities 全 False、SCOPES 无行 → 读缺 repo:read / 治理动作拒。
    user = {"id": 7, "auth_type": "unknown_type", "token_type": "unknown_type",
            "session_key": "worker:t-demo"}
    with pytest.raises(HTTPException) as ei:
        gra._deny_takeover_mutations(_req("GET", "/api/git-repo/a/b/issues"), user)
    detail = ei.value.detail
    assert detail["error_code"] == "repo_scope_denied"
    assert detail["failure_layer"] == "repo_scope"


def test_governance_denied_reports_repo_scope(monkeypatch):
    """治理动作被拒（merge 等）→ failure_layer=repo_scope，既有字段不回归。"""
    monkeypatch.setattr(gra, "_audit_takeover_write", lambda *a, **k: None)
    # 未知 auth_type：capabilities 全 False、SCOPES 无行 → 读缺 repo:read / 治理动作拒。
    user = {"id": 7, "auth_type": "unknown_type", "token_type": "unknown_type",
            "session_key": "worker:t-demo"}
    with pytest.raises(HTTPException) as ei:
        gra._deny_takeover_mutations(_req("PUT", "/api/git-repo/a/b/pulls/1/merge"), user)
    detail = ei.value.detail
    assert detail["error_code"] == "takeover_governance_denied"
    assert detail["failure_layer"] == "repo_scope"


def test_session_repo_scope_deny_detail_reports_repo_scope():
    """关联仓能力位不足 / 越出作用域的 detail 带失败层（未到达上游）。"""
    from src.api.session_repo_scope import REASON_REPO_OUT_OF_SCOPE, _deny_detail
    detail = _deny_detail(
        {"session_key": "worker:t-demo"}, "gitee:a/b", "read",
        {"session_repo": "gitee:a/b", "linked": [], "scene_id": "s1"},
        REASON_REPO_OUT_OF_SCOPE)
    assert detail["failure_layer"] == "repo_scope"
    assert detail["recovery"]


# ---------- ③ 路径 B 凭据回落（#6006 根因） ----------

def test_path_b_falls_back_to_owner_pat_not_global_bot(monkeypatch):
    """路径 B 无仓库级 bot 行：回帖身份为空 → 执行链 token（归属者 PAT）。

    Issue #6006：此前 ``_repo_token`` 优先旁路取全局 bot，而全局 bot 不是用户私仓
    成员 → 该会话内全部 git-repo 端点 403。此处锁「不再落到全局 bot」。
    """
    mod = gra._provider_module(_P)
    monkeypatch.setattr("src.kernel.token_service.get_bot_identity_token",
                        lambda repo_key: "")
    monkeypatch.setattr(mod, "bot_token", lambda repo_key: "OWNER_PAT")
    monkeypatch.setattr(gra, "_audit_bot_credential", lambda *a, **k: None)

    tok = gra._repo_token(_OWNER, _REPO, dict(_USER), _P)
    assert str(tok) == "OWNER_PAT"
    assert tok.ident == f"{_P}:{_OWNER}/{_REPO}"


def test_path_b_with_repo_level_bot_row_keeps_bot_identity(monkeypatch):
    """路径 B 有仓库级 bot 行（rc）时仍优先 bot 身份（#89 回帖语义不回归）。"""
    mod = gra._provider_module(_P)
    monkeypatch.setattr("src.kernel.token_service.get_bot_identity_token",
                        lambda repo_key: "RC_BOT_TOKEN")
    monkeypatch.setattr(mod, "bot_token", lambda repo_key: "OWNER_PAT")
    monkeypatch.setattr(gra, "_audit_bot_credential", lambda *a, **k: None)

    tok = gra._repo_token(_OWNER, _REPO, dict(_USER), _P)
    assert str(tok) == "RC_BOT_TOKEN"


# ---------- ④ 通用 403 状态词归层须与 repo_scope 定义一致 ----------

def test_generic_forbidden_403_not_misread_as_repo_scope():
    """通用状态词 ``Forbidden`` 是上游已拒绝，不得判成「未到达上游」的 repo_scope。

    repo_scope 的定义是「会话 token 可操作仓不含目标仓/能力位不足，未到达上游」；
    通用 403 已到达上游，归层应为 token_resolve（解析出的凭据被上游拒绝）。
    """
    from src.kernel.credential_errors import classify_failure_layer

    assert classify_failure_layer(403, "Forbidden") == "token_resolve"
    assert classify_failure_layer(403, "403 Forbidden") == "token_resolve"
    # 裸报文与通用状态词一致归解析层（原逻辑对 ``Access forbidden`` 已是 token_resolve）。
    assert classify_failure_layer(403, "Access forbidden") == "token_resolve"


def test_explicit_scope_rejection_still_repo_scope():
    """明确的作用域/关联仓/能力位拒绝（未到达上游）仍归 repo_scope。"""
    from src.kernel.credential_errors import classify_failure_layer

    for text in ("insufficient scope for this repository", "out of scope",
                 "linked repo not granted", "capability repo:write missing"):
        assert classify_failure_layer(403, text) == "repo_scope", text