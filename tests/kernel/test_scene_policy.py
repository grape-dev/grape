from __future__ import annotations

import pytest

from src.kernel.scene_policy import (
    SCENE_POLICIES, Scene, credential_source, decide, is_pseudo_scope)

REPO_A = "gitcode:owner-a/repo-a"
REPO_B = "gitee:owner-b/repo-b"
CHAT_SCOPE = "chat:42"


def test_s1_git_credential_same_repo_allows():
    d = decide(Scene.GIT_CREDENTIAL, REPO_A, REPO_A, target_provider="gitcode")
    assert d.ok and not d.cross_repo


def test_s2_git_credential_cross_repo_denied():
    d = decide(Scene.GIT_CREDENTIAL, REPO_A, REPO_B, target_provider="gitee")
    assert not d.ok and d.code == "CROSS_REPO_NOT_LINKED"


def test_s3_git_credential_provider_must_match():
    d = decide(Scene.GIT_CREDENTIAL, "gitcode:o/r", "gitcode:o/r", target_provider="gitee")
    assert not d.ok and d.code == "PROVIDER_SCOPE_MISMATCH"


def test_s4_git_credential_rejects_pseudo_scope():
    d = decide(Scene.GIT_CREDENTIAL, CHAT_SCOPE, REPO_A, target_provider="gitcode")
    assert not d.ok and d.code == "SESSION_NOT_REPO_BOUND" and d.pseudo_scope


def test_s5_project_info_is_repo_bound():
    assert decide(Scene.PROJECT_INFO, REPO_A, REPO_A).ok
    d = decide(Scene.PROJECT_INFO, REPO_A, REPO_B)
    assert not d.ok and d.code == "REPO_SCOPE_MISMATCH"


def test_s6_task_notify_cross_repo_allowed_with_visibility():
    d = decide(Scene.TASK_NOTIFY, REPO_A, REPO_B, access_check=lambda target: target == REPO_B)
    assert d.ok and d.cross_repo


def test_s7_task_notify_cross_repo_denied_without_visibility():
    d = decide(Scene.TASK_NOTIFY, REPO_A, REPO_B, access_check=lambda target: False)
    assert not d.ok and d.code == "CROSS_REPO_DENIED"


def test_s8_chat_pseudo_scope_allowed_on_task_plane():
    d = decide(Scene.TASK_NOTIFY, CHAT_SCOPE, REPO_B, access_check=lambda target: target == REPO_B)
    assert d.ok and d.cross_repo and d.pseudo_scope


def test_s9_chat_pseudo_scope_denied_without_visibility():
    d = decide(Scene.TASK_NOTIFY, CHAT_SCOPE, REPO_B, access_check=lambda target: False)
    assert not d.ok and d.code == "SESSION_NOT_REPO_BOUND"


def test_s10_task_self_access_stays_repo_bound():
    d = decide(Scene.TASK_ACCESS, REPO_A, REPO_B, access_check=lambda target: True)
    assert not d.ok and d.code == "REPO_SCOPE_MISMATCH"


def test_s11_unregistered_scene_is_denied():
    d = decide("not_a_scene", REPO_A, REPO_A)
    assert not d.ok and d.code == "SCENE_NOT_REGISTERED"


def test_s12_credential_source_is_derived_from_scene():
    assert credential_source(Scene.GIT_CREDENTIAL) == "explicit_rc_first"
    assert credential_source(Scene.PROJECT_INFO) == "none"
    assert credential_source(Scene.ISSUE_OP) == "resolver_chain"
    assert set(SCENE_POLICIES) >= {Scene.GIT_CREDENTIAL, Scene.TASK_NOTIFY, Scene.DISPATCH}


def test_s13_pseudo_scope_detection():
    assert is_pseudo_scope("") and is_pseudo_scope(CHAT_SCOPE)
    assert not is_pseudo_scope(REPO_A)

def test_s14_legacy_unbound_token_stays_compatible():
    assert decide(Scene.GIT_CREDENTIAL, "", REPO_A).ok
    assert decide(Scene.PROJECT_INFO, "", REPO_A).ok
    d = decide(Scene.GIT_CREDENTIAL, CHAT_SCOPE, REPO_A)
    assert not d.ok and d.code == "SESSION_NOT_REPO_BOUND"


def test_s15_git_credential_authorized_repo_allows_cross_repo():
    d = decide(Scene.GIT_CREDENTIAL, REPO_A, REPO_B,
               linked_repos=[REPO_B])
    assert d.ok and d.cross_repo and d.linked_repo


def test_s16_git_credential_issue_implementation_repo_allows_cross_repo():
    d = decide(Scene.GIT_CREDENTIAL, REPO_A, REPO_B,
               authorized_repos={"gitee:owner-b/repo-b": "issue_implementation_repo"})
    assert d.ok and d.cross_repo and d.authorized_scope == "issue_implementation_repo"


def test_s17_git_credential_non_linked_repo_uses_cross_repo_not_linked():
    d = decide(Scene.GIT_CREDENTIAL, REPO_A, REPO_B,
               linked_repos=["gitcode:owner-c/repo-c"])
    assert not d.ok and d.code == "CROSS_REPO_NOT_LINKED" and d.missing


def test_s18_git_credential_linked_repo_provider_must_match():
    d = decide(Scene.GIT_CREDENTIAL, REPO_A, REPO_B,
               linked_repos=["gitee:owner-b/repo-b"], target_provider="gitcode")
    assert not d.ok and d.code == "PROVIDER_SCOPE_MISMATCH" and d.missing
