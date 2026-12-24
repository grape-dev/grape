"""git-credential 的授权面（QA A9）：仓库作用域 + chat 不得回落归属者。

两条缺陷（证据见 PR #1946 第 6 轮架构守护审查）：

  1. 会话 token 只校验了 auth_type，没有把路径 {owner}/{repo} 与 token 的 repo_key
     比对 → 持 A 仓 tk_ 的 agent 可以对 B 仓换券，拿到 B 仓凭据；
  2. `chat` 分支的用户档第二级回落到归属者 → 非 owner 的 chat 会话在自己没有凭据时
     拿到 owner 的 PAT，可以 owner 身份 clone/push/评论（代签 + 权限放大）。

本组用例锁五件事：
  S1 跨仓换券 → 403（仓库作用域不匹配），不得走到取券；
  S2 同仓 → 不因作用域被拒（回归保护）；
  S3 路径 owner 带 provider 前缀但语义同仓 → 通过；
  S4 chat 自己无凭据、归属者有凭据 → 不得返回归属者 token（期望 424 可判定码）；
  S5 devops（非 chat）仍可回落归属者（path-B 原始语义，回归保护）。
"""
from __future__ import annotations

import pytest
from fastapi import HTTPException

from src.domains.mgmt.routes.repos import _repo_platform_token

OWNER_PAT = "owner-pat"


def _wire(monkeypatch, *, host_user_id: str = "owner-1", host_login: str = "owner",
          owner_token: str = OWNER_PAT, session_token: str = ""):
    import src.api.deps as deps
    import src.domains.mgmt.user.db as udb
    import src.domains.mgmt.user.repo_manager as rm
    import src.kernel.token_resolver as tr

    monkeypatch.setattr(rm, "repo_token_getters", lambda provider: {})
    monkeypatch.setattr(udb, "get_repo_credential_meta", lambda repo_key, cred_type: None)
    monkeypatch.setattr(udb, "get_host_user_id", lambda repo_key: host_user_id)
    monkeypatch.setattr(udb, "get_host_vcs_username", lambda repo_key: host_login)

    def _get_user_token(username, user_id="", provider="gitcode"):
        if username == host_login:
            return owner_token
        return session_token

    monkeypatch.setattr(deps, "get_user_token_for", _get_user_token)

    class _EmptyResolver:
        """Issue #3713：换券路由改问共享选择器（`resolve_exec_token`），假件必须同形。

        「空」= 无显式 rc 行且整条链无 token（stage=""、token=""），于是落到用户档，
        这里要锁的是**授权面**（chat 不得代签 owner），不是取券细节。
        """

        def __init__(self, provider, *, bypass_path_b=False):
            pass

        def resolve_exec_token(self, repo_key):
            from src.kernel.token_resolver import TokenResult

            return TokenResult(token="", level="", repo_key=repo_key)

        def get_token(self, repo_key):
            return ""

    monkeypatch.setattr(tr, "TokenResolver", _EmptyResolver)
    # Issue #4393 回归修复：换券路由从 mgmt.vcs 取 create_provider，
    # 旧用例误 patch 到 token_resolver 上（该模块无此符号）会让整组用例在
    # 收集后统一 AttributeError。这里按真实 import 面打桩（选择器已假，无外部调用）。
    import src.domains.mgmt.vcs as mgmt_vcs
    monkeypatch.setattr(mgmt_vcs, "create_provider", lambda provider: object())
    monkeypatch.setattr("src.domains.mgmt.public.create_provider", lambda provider: object(),
                        raising=False)


def _session(repo_key: str = "", agent_type: str = "coding", uid="0", username="", session_key=""):
    return {"auth_type": "session_token", "id": uid, "username": username,
            "agent_type": agent_type, "repo_key": repo_key,
            "session_key": session_key}


def test_s1_cross_repo_token_is_rejected(monkeypatch):
    """S1：tk_ 绑定 a/r，路径却是 b/r → 403，不得换券。"""
    _wire(monkeypatch)
    with pytest.raises(HTTPException) as ei:
        _repo_platform_token("b", "r", _session("gitcode:a/r"), "gitcode")
    assert ei.value.status_code == 403
    assert "授权范围" in str(ei.value.detail)


def test_cross_repo_token_403_has_issue_4996_diagnostics(monkeypatch):
    _wire(monkeypatch)
    with pytest.raises(HTTPException) as ei:
        _repo_platform_token("b", "r", _session("gitcode:a/r"), "gitcode")
    assert ei.value.status_code == 403
    detail = ei.value.detail
    assert detail["error_code"] == "CROSS_REPO_NOT_LINKED"
    assert detail["target_repo_key"] == "gitcode:b/r"
    assert detail["session_repo_key"] == "gitcode:a/r"
    assert detail["authorized_scope"] == "repo_bound"
    assert isinstance(detail["missing"], list)


def test_s2_same_repo_passes_scope_gate(monkeypatch):
    """S2：tk_ 绑定与路径一致 → 不因作用域被拒（其余档位照常返回 owner token）。"""
    _wire(monkeypatch)
    tok = _repo_platform_token("a", "r", _session("gitcode:a/r"), "gitcode")
    assert tok == OWNER_PAT


def test_s3_provider_prefixed_path_matches(monkeypatch):
    """S3：路径 owner 带 `gitcode:` 前缀、语义同仓 → 通过（Issue #466 形态）。"""
    _wire(monkeypatch)
    tok = _repo_platform_token("gitcode:a", "r", _session("gitcode:a/r"), "gitcode")
    assert tok == OWNER_PAT


def test_s4_chat_must_not_fall_back_to_owner(monkeypatch):
    """S4：chat 会话自己无凭据、归属者有 → 不得返回归属者 PAT（此前会返回）。"""
    _wire(monkeypatch, session_token="")
    with pytest.raises(HTTPException) as ei:
        _repo_platform_token("a", "r", _session("gitcode:a/r", agent_type="chat",
                                                uid="42", username="alice"), "gitcode")
    assert ei.value.status_code == 424
    assert "CREDENTIAL_NOT_CONFIGURED" in str(ei.value.detail)


def test_s5_devops_still_falls_back_to_owner(monkeypatch):
    """S5：devops 事件（非 chat）维持 path-B 原始语义 —— 归属者优先。"""
    _wire(monkeypatch)
    tok = _repo_platform_token("a", "r", _session("gitcode:a/r", agent_type="coding"), "gitcode")
    assert tok == OWNER_PAT


def test_s6_token_without_repo_key_keeps_legacy_behavior(monkeypatch):
    """S6：历史 token 没有 repo_key → 保持旧行为（本仓实测 0 行，清零后可关）。"""
    _wire(monkeypatch)
    tok = _repo_platform_token("a", "r", _session(""), "gitcode")
    assert tok == OWNER_PAT

def test_s7_provider_must_match(monkeypatch):
    """S7：`gitcode:o/r` 的会话打 `?provider=gitee` 读同名仓 → 403（平台不匹配）。

    同名不同平台是两套凭据；跨平台关联仓需要显式登记关联关系，不能靠这里放开。
    """
    _wire(monkeypatch)
    with pytest.raises(HTTPException) as ei:
        _repo_platform_token("a", "r", _session("gitcode:a/r"), "gitee")
    assert ei.value.status_code == 403
    assert "平台不匹配" in str(ei.value.detail)


def test_s8_bare_repo_key_defaults_to_gitcode(monkeypatch):
    """S8：无前缀 repo_key 按 gitcode 解释（to_repo_key 既有约定）→ 请求 gitcode 通过。"""
    _wire(monkeypatch)
    tok = _repo_platform_token("a", "r", _session("a/r"), "gitcode")
    assert tok == OWNER_PAT


def test_s9_bare_repo_key_cannot_borrow_other_provider(monkeypatch):
    """S9：无前缀 repo_key 请求 gitee → 403（裸键不等于"任意平台"）。"""
    _wire(monkeypatch)
    with pytest.raises(HTTPException) as ei:
        _repo_platform_token("a", "r", _session("a/r"), "gitee")
    assert ei.value.status_code == 403


def test_s10_chat_pseudo_scope_cannot_take_credentials(monkeypatch):
    """S10：chat 的 `chat:<uid>` 伪作用域不能换券（chat 需要先绑仓，属单独场景）。"""
    _wire(monkeypatch)
    with pytest.raises(HTTPException) as ei:
        _repo_platform_token("a", "r", _session("chat:42", agent_type="chat",
                                                uid="42", username="alice"), "gitcode")
    assert ei.value.status_code == 403
    assert "SESSION_NOT_REPO_BOUND" in str(ei.value.detail)


def test_s11_scene_linked_repo_can_take_credentials(monkeypatch):
    """Issue #4393：场景 linked_repos 内的关联仓可换取凭据（不再 403）。"""
    _wire(monkeypatch)
    import src.domains.mgmt.routes.repos as repos_mod
    monkeypatch.setattr(repos_mod, "_session_scene_linked_repo_keys",
                        lambda user: {"gitcode:a/r": "scene_linked_repos",
                                    "gitcode:b/r": "scene_linked_repos"})
    tok = _repo_platform_token("b", "r", _session("gitcode:a/r", session_key="t1"),
                               "gitcode")
    assert tok == OWNER_PAT


def test_s12_non_linked_repo_rejected_with_scope_gap_text(monkeypatch):
    """Issue #4393：非关联仓仍拒绝，文案与错误码可区分「不在场景关联范围」。"""
    _wire(monkeypatch)
    import src.domains.mgmt.routes.repos as repos_mod
    monkeypatch.setattr(repos_mod, "_session_scene_linked_repo_keys",
                        lambda user: {"gitcode:a/r": "scene_linked_repos"})
    with pytest.raises(HTTPException) as ei:
        _repo_platform_token("b", "r", _session("gitcode:a/r", session_key="t1"),
                             "gitcode")
    assert ei.value.status_code == 403
    assert "CROSS_REPO_NOT_LINKED" in str(ei.value.detail)
    assert "仓库不在授权范围" in str(ei.value.detail)


def test_s13_linked_repo_without_credentials_reports_unhosted(monkeypatch):
    """Issue #4393：关联仓在本场景白名单但未托管凭据 → 424 文案指明关联仓库未托管。"""
    _wire(monkeypatch, host_user_id="", owner_token="")
    import src.domains.mgmt.routes.repos as repos_mod
    monkeypatch.setattr(repos_mod, "_session_scene_linked_repo_keys",
                        lambda user: {"gitcode:a/r": "scene_linked_repos",
                                    "gitcode:b/r": "scene_linked_repos"})
    with pytest.raises(HTTPException) as ei:
        _repo_platform_token("b", "r", _session("gitcode:a/r", session_key="t1"),
                             "gitcode")
    assert ei.value.status_code == 424
    assert "授权仓库未托管 git 凭据" in str(ei.value.detail)
def test_issue_implementation_repo_can_take_git_credential(monkeypatch):
    _wire(monkeypatch)
    import src.domains.mgmt.routes.repos as repos_mod
    monkeypatch.setattr(repos_mod, "_session_scene_linked_repo_keys", lambda user: {})
    monkeypatch.setattr(repos_mod, "_issue_implementation_repo_key",
                        lambda user: "gitcode:b/r")
    tok = _repo_platform_token("b", "r", _session("gitcode:a/r"), "gitcode")
    assert tok == OWNER_PAT


def test_scene_linked_repo_can_take_git_credential(monkeypatch):
    _wire(monkeypatch)
    import src.domains.mgmt.routes.repos as repos_mod
    monkeypatch.setattr(repos_mod, "_session_scene_linked_repo_keys",
                        lambda user: {"gitcode:b/r": "scene_linked_repos"})
    monkeypatch.setattr(repos_mod, "_issue_implementation_repo_key", lambda user: "")
    tok = _repo_platform_token("b", "r", _session("gitcode:a/r"), "gitcode")
    assert tok == OWNER_PAT


def test_issue_implementation_repo_without_credential_returns_424(monkeypatch):
    _wire(monkeypatch, owner_token="")
    import src.domains.mgmt.routes.repos as repos_mod
    monkeypatch.setattr(repos_mod, "_session_scene_linked_repo_keys", lambda user: {})
    monkeypatch.setattr(repos_mod, "_issue_implementation_repo_key",
                        lambda user: "gitcode:b/r")
    with pytest.raises(HTTPException) as ei:
        _repo_platform_token("b", "r", _session("gitcode:a/r"), "gitcode")
    assert ei.value.status_code == 424
    assert "授权仓库未托管 git 凭据" in ei.value.detail["message"]


def test_scope_denial_exposes_member_sources_for_audit(monkeypatch):
    """Issue #6853：403 诊断带作用域成员及来源，签发/拒绝可审计追溯。"""
    _wire(monkeypatch)
    import src.domains.mgmt.routes.repos as repos_mod
    monkeypatch.setattr(repos_mod, "_session_scene_linked_repo_keys",
                        lambda user: {"gitcode:a/r": "task_repo"})
    monkeypatch.setattr(repos_mod, "_issue_implementation_repo_key", lambda user: "")
    with pytest.raises(HTTPException) as ei:
        _repo_platform_token("b", "r", _session("gitcode:a/r"), "gitcode")
    detail = ei.value.detail
    assert detail["scope_members"] == [{"repo_key": "gitcode:a/r", "source": "task_repo"}]
    assert detail["issued_at"]


def test_issue_body_declared_target_can_take_git_credential(monkeypatch):
    """Issue #6853 端到端：正文声明目标仓 → 换券集合纳入 → 目标仓签发成功。"""
    _wire(monkeypatch)
    import src.domains.mgmt.public as mgmt_public
    import src.domains.runtime.public as rt
    import src.domains.runtime.engine.target_repo_dispatch as trd
    from src.domains.mgmt.routes import repos as repos_mod

    host = "gitcode:feedback/practicehub"
    target = "gitcode:Lingxi-HandsOn/practices-codearts-docs"
    monkeypatch.setattr(rt, "task_issue_repo", lambda task_id: ("#5", host))
    monkeypatch.setattr("src.api.session_store.resolve_scene_id",
                        lambda repo_key, issue_id="": "scene-1")
    monkeypatch.setattr(mgmt_public, "scene_linked_repos_any",
                        lambda scene_id, repo_key: ("", "{}"))
    monkeypatch.setattr("src.api.session_store.get_scene_advanced_options",
                        lambda repo_key, scene_id: {})
    monkeypatch.setattr(repos_mod, "_issue_implementation_repo_key", lambda user: "")
    monkeypatch.setenv("GRAPE_ISSUE_TARGET_ALLOWED_ORGS", "Lingxi-HandsOn")
    monkeypatch.setattr(
        trd, "fetch_issue_body",
        lambda repo_key, issue, **kw: "## 目标\n- **目标仓库**：Lingxi-HandsOn/practices-codearts-docs\n")

    tok = _repo_platform_token(
        "Lingxi-HandsOn", "practices-codearts-docs",
        _session(host, session_key="task-1"), "gitcode")
    assert tok == OWNER_PAT
