from __future__ import annotations

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from src.domains.runtime.issues_center import _require_session_repo_token

REPO_A = "gitcode:owner-a/repo-a"
REPO_B = "gitee:owner-b/repo-b"


def _req(token: str = "tk_test") -> Request:
    scope = {"type": "http", "headers": [(b"authorization", f"Bearer {token}".encode())]}
    return Request(scope)


@pytest.fixture()
def wired(monkeypatch):
    import src.domains.mgmt.public as mgmt_public
    import src.kernel.auth_sdk.auth_token as at

    state = {"info": {"repo_key": REPO_A, "user_id": "42", "agent_type": "chat"},
             "visible": {REPO_B}}

    monkeypatch.setattr(at, "verify_session_token",
                        lambda token: dict(state["info"]) if token != "bad" else None)
    monkeypatch.setattr(mgmt_public, "get_managed_repos",
                        lambda uid, *a, **k: [{"repo_key": rk} for rk in state["visible"]])
    return state


def test_s1_chat_pseudo_scope_allowed_when_user_sees_target(wired):
    wired["info"]["repo_key"] = "chat:42"
    info = _require_session_repo_token(_req(), REPO_B)
    assert info["agent_type"] == "chat"


def test_s2_chat_pseudo_scope_denied_when_not_visible(wired):
    wired["info"]["repo_key"] = "chat:42"
    wired["visible"] = set()
    with pytest.raises(HTTPException) as ei:
        _require_session_repo_token(_req(), REPO_B)
    assert ei.value.status_code == 403
    assert "SESSION_NOT_REPO_BOUND" in str(ei.value.detail)


def test_s3_same_repo_allowed(wired):
    info = _require_session_repo_token(_req(), REPO_A)
    assert info["repo_key"] == REPO_A


def test_s4_cross_repo_dispatch_allowed_with_visibility(wired):
    wired["info"]["repo_key"] = "gitcode:owner-a/parent-repo"
    wired["info"]["agent_type"] = "issue"
    info = _require_session_repo_token(_req(), REPO_B)
    assert info["agent_type"] == "issue"


def test_s5_cross_repo_denied_without_visibility(wired):
    wired["info"]["repo_key"] = "gitcode:owner-a/parent-repo"
    wired["visible"] = set()
    with pytest.raises(HTTPException) as ei:
        _require_session_repo_token(_req(), REPO_B)
    assert ei.value.status_code == 403
    assert "CROSS_REPO_DENIED" in str(ei.value.detail)


def test_s6_self_task_access_stays_repo_bound(wired):
    from src.kernel.scene_policy import Scene

    wired["info"]["repo_key"] = "gitcode:owner-a/parent-repo"
    with pytest.raises(HTTPException) as ei:
        _require_session_repo_token(_req(), REPO_B, scene=Scene.TASK_ACCESS)
    assert ei.value.status_code == 403
    assert "REPO_SCOPE_MISMATCH" in str(ei.value.detail)


def test_s7_missing_token_rejected(wired):
    with pytest.raises(HTTPException) as ei:
        _require_session_repo_token(_req(token=""), REPO_A)
    assert ei.value.status_code == 403
    assert "需会话 token" in str(ei.value.detail)


def test_s8_invalid_token_rejected(wired):
    with pytest.raises(HTTPException) as ei:
        _require_session_repo_token(_req(token="bad"), REPO_A)
    assert ei.value.status_code == 403
    assert "会话 token 无效" in str(ei.value.detail)
