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

        def __init__(self, provider, *, bypass_path_b=False):
            pass

        def resolve_exec_token(self, repo_key):
            from src.kernel.token_resolver import TokenResult

            return TokenResult(token="", level="", repo_key=repo_key)

        def get_token(self, repo_key):
            return ""

    monkeypatch.setattr(tr, "TokenResolver", _EmptyResolver)
    import src.domains.mgmt.vcs as mgmt_vcs
    monkeypatch.setattr(mgmt_vcs, "create_provider", lambda provider: object())
    monkeypatch.setattr("src.domains.mgmt.public.create_provider", lambda provider: object(),
                        raising=False)


def _session(repo_key: str = "", agent_type: str = "coding", uid="0", username="", session_key=""):
    return {"auth_type": "session_token", "id": uid, "username": username,
            "agent_type": agent_type, "repo_key": repo_key,
            "session_key": session_key}


def test_s1_cross_repo_token_is_rejected(monkeypatch):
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
    _wire(monkeypatch)
    tok = _repo_platform_token("a", "r", _session("gitcode:a/r"), "gitcode")
    assert tok == OWNER_PAT


def test_s3_provider_prefixed_path_matches(monkeypatch):
    _wire(monkeypatch)
    tok = _repo_platform_token("gitcode:a", "r", _session("gitcode:a/r"), "gitcode")
    assert tok == OWNER_PAT


def test_s4_chat_must_not_fall_back_to_owner(monkeypatch):
    _wire(monkeypatch, session_token="")
    with pytest.raises(HTTPException) as ei:
        _repo_platform_token("a", "r", _session("gitcode:a/r", agent_type="chat",
                                                uid="42", username="alice"), "gitcode")
    assert ei.value.status_code == 424
    assert "CREDENTIAL_NOT_CONFIGURED" in str(ei.value.detail)


def test_s5_devops_still_falls_back_to_owner(monkeypatch):
    _wire(monkeypatch)
    tok = _repo_platform_token("a", "r", _session("gitcode:a/r", agent_type="coding"), "gitcode")
    assert tok == OWNER_PAT


def test_s6_token_without_repo_key_keeps_legacy_behavior(monkeypatch):
    _wire(monkeypatch)
    tok = _repo_platform_token("a", "r", _session(""), "gitcode")
    assert tok == OWNER_PAT

def test_s7_provider_must_match(monkeypatch):
    _wire(monkeypatch)
    with pytest.raises(HTTPException) as ei:
        _repo_platform_token("a", "r", _session("gitcode:a/r"), "gitee")
    assert ei.value.status_code == 403
    assert "平台不匹配" in str(ei.value.detail)


def test_s8_bare_repo_key_defaults_to_gitcode(monkeypatch):
    _wire(monkeypatch)
    tok = _repo_platform_token("a", "r", _session("a/r"), "gitcode")
    assert tok == OWNER_PAT


def test_s9_bare_repo_key_cannot_borrow_other_provider(monkeypatch):
    _wire(monkeypatch)
    with pytest.raises(HTTPException) as ei:
        _repo_platform_token("a", "r", _session("a/r"), "gitee")
    assert ei.value.status_code == 403


def test_s10_chat_pseudo_scope_cannot_take_credentials(monkeypatch):
    _wire(monkeypatch)
    with pytest.raises(HTTPException) as ei:
        _repo_platform_token("a", "r", _session("chat:42", agent_type="chat",
                                                uid="42", username="alice"), "gitcode")
    assert ei.value.status_code == 403
    assert "SESSION_NOT_REPO_BOUND" in str(ei.value.detail)


def test_s11_scene_linked_repo_can_take_credentials(monkeypatch):
    _wire(monkeypatch)
    import src.domains.mgmt.routes.repos as repos_mod
    monkeypatch.setattr(repos_mod, "_session_scene_linked_repo_keys",
                        lambda user: {"gitcode:a/r": "scene_linked_repos",
                                    "gitcode:b/r": "scene_linked_repos"})
    tok = _repo_platform_token("b", "r", _session("gitcode:a/r", session_key="t1"),
                               "gitcode")
    assert tok == OWNER_PAT


def test_s12_non_linked_repo_rejected_with_scope_gap_text(monkeypatch):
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
