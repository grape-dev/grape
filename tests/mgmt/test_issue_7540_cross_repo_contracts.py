"""Issue #7540: cross-repo branches/info/workspace deny without leaking the host path."""
from __future__ import annotations

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from src.api import git_repo_api as git_api
from src.api import session_repo_scope as srs
from src.api.deps import get_current_user_or_api_key
from src.api.main import app
from src.domains.mgmt.routes import repos as repos_route

OWNER = "owner7540"
REPO = "target"
SESSION_REPO = f"gitcode:{OWNER}/main"


def _session_user(repo_key=SESSION_REPO):
    return {"id": "u7540", "username": "", "auth_type": "session_token",
            "repo_key": repo_key, "agent_type": "coding", "session_key": "t7540"}


def _takeover_user(repo_key="gitcode:owner7540/other"):
    return {"id": "u7540", "username": "taker", "auth_type": "takeover",
            "repo_key": repo_key, "agent_type": "coding",
            "session_key": "takeover:t7540"}


def _user_scope_user():
    return {"id": "u7540", "username": "owner", "auth_type": "api_key",
            "repo_key": SESSION_REPO}


def _assert_no_workspace_path(detail):
    from src.kernel.repo_key import workspace_repo_dir
    assert workspace_repo_dir(f"gitcode:{OWNER}/{REPO}") not in str(detail)
    assert "/root/" not in str(detail)


def test_workspace_cross_repo_session_token_forbidden(monkeypatch):
    with pytest.raises(HTTPException) as exc:
        repos_route.get_repo_workspace(OWNER, REPO, task_id="", user=_session_user(), p="gitcode")
    assert exc.value.status_code == 403
    assert exc.value.detail["error_code"] == "repo_scope_denied"
    _assert_no_workspace_path(exc.value.detail)


def test_workspace_cross_repo_takeover_token_forbidden(monkeypatch):
    with pytest.raises(HTTPException) as exc:
        repos_route.get_repo_workspace(OWNER, REPO, task_id="", user=_takeover_user(), p="gitcode")
    assert exc.value.status_code == 403
    _assert_no_workspace_path(exc.value.detail)


def test_workspace_session_token_without_bound_repo_fails_closed(monkeypatch):
    with pytest.raises(HTTPException) as exc:
        repos_route.get_repo_workspace(OWNER, REPO, task_id="",
                                       user=_session_user(repo_key=""), p="gitcode")
    assert exc.value.status_code == 403
    _assert_no_workspace_path(exc.value.detail)


def test_workspace_user_scope_cross_repo_forbidden(monkeypatch):
    monkeypatch.setattr("src.api.deps.user_manages_repo", lambda *a, **k: False)
    with pytest.raises(HTTPException) as exc:
        repos_route.get_repo_workspace(OWNER, REPO, task_id="",
                                       user=_user_scope_user(), p="gitcode")
    assert exc.value.status_code == 403
    _assert_no_workspace_path(exc.value.detail)


def test_workspace_session_token_same_repo_allowed(monkeypatch):
    out = repos_route.get_repo_workspace(OWNER, REPO, task_id="",
                                         user=_session_user(repo_key=f"gitcode:{OWNER}/{REPO}"),
                                         p="gitcode")
    assert out["clone_url"].endswith(f"/{OWNER}/{REPO}.git")


def _client():
    return TestClient(app)


def test_branches_and_info_user_scope_cross_repo_forbidden(monkeypatch):
    monkeypatch.setattr("src.api.deps.user_manages_repo", lambda *a, **k: False)
    app.dependency_overrides[get_current_user_or_api_key] = _user_scope_user
    try:
        client = _client()
        for path in (f"/api/git-repo/{OWNER}/{REPO}/branches",
                     f"/api/git-repo/{OWNER}/{REPO}"):
            resp = client.get(path)
            assert resp.status_code == 403, resp.text
            assert resp.json()["detail"]["error_code"] == "repo_scope_denied"
    finally:
        app.dependency_overrides.clear()


def test_branches_and_info_session_token_cross_repo_forbidden(monkeypatch):
    from src.api import git_repo_api as api_mod
    monkeypatch.setenv(srs.ENV_MODE, srs.MODE_ENFORCE)
    srs.reset_scope_cache()
    monkeypatch.setattr(srs, "_resolve_scope", lambda user: {
        "session_repo": SESSION_REPO, "linked": [], "scene_id": "", "issue_id": ""})
    try:
        for fn in (lambda: api_mod.list_branches(OWNER, REPO, 50, _session_user(), "gitcode"),
                   lambda: api_mod.get_repo_info(OWNER, REPO, _session_user(), "gitcode")):
            with pytest.raises(HTTPException) as exc:
                fn()
            assert exc.value.status_code == 403
            assert exc.value.detail["error_code"] == srs.ERROR_CODE
    finally:
        srs.reset_scope_cache()


def test_branches_and_info_takeover_token_cross_repo_forbidden(monkeypatch):
    from src.api import git_repo_api as api_mod
    for fn in (lambda: api_mod.list_branches(OWNER, REPO, 50, _takeover_user(), "gitcode"),
               lambda: api_mod.get_repo_info(OWNER, REPO, _takeover_user(), "gitcode")):
        with pytest.raises(HTTPException) as exc:
            fn()
        assert exc.value.status_code == 403
        assert "仅限其任务仓库" in exc.value.detail["message"]
