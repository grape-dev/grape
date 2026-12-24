
import os
import sys

os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(
    os.path.dirname(__file__), "..", "data", "test_sessions.db"))

import pytest
from fastapi import HTTPException

from src.api.auth_caps import (
    AGENT_SELF,
    CAPABILITIES,
    CRITERIA_REPO_WRITE,
    INTERACTIVE_ONLY,
    ISSUE_CLOSE,
    ISSUE_WRITE,
    KNOWLEDGE_WRITE,
    PR_CREATE,
    PR_UPDATE,
    REPO_CRITERIA_WRITE,
    REPO_MERGE, REPO_SESSION,
    REPO_PUSH, REVIEW_DECIDE, USER_SCOPE, criteria_repo_write_denial, has_capability,
    has_scope, is_api_key,
    is_internal, is_jwt_or_api_key, is_worker_or_api_key, is_worker_session,
    session_can_write_repo,
)
from src.api.deps import require_jwt_only, require_no_session_token


def _user(auth_type: str) -> dict:
    return {"id": 1, "username": "tester", "auth_type": auth_type,
            "token": "x", "token_type": auth_type}


ALL_CAPS = (REPO_SESSION, AGENT_SELF, REVIEW_DECIDE, USER_SCOPE, INTERACTIVE_ONLY,
            CRITERIA_REPO_WRITE)
ALL_TYPES = ("session_token", "takeover", "api_key", "jwt", "internal")


def test_matrix_shape():
    for t in ALL_TYPES:
        assert t in CAPABILITIES, f"{t} 未登记到能力矩阵"
        assert set(CAPABILITIES[t]) == set(ALL_CAPS), f"{t} 的能力位不完整"


@pytest.mark.parametrize("auth_type,cap,expected", [
    ("session_token", REPO_SESSION, True),
    ("session_token", AGENT_SELF, True),
    ("session_token", REVIEW_DECIDE, True),
    ("session_token", USER_SCOPE, False),
    ("session_token", INTERACTIVE_ONLY, False),
    ("takeover", REPO_SESSION, True),
    ("takeover", AGENT_SELF, False),
    ("takeover", REVIEW_DECIDE, True),
    ("takeover", USER_SCOPE, False),
    ("takeover", INTERACTIVE_ONLY, False),
    ("api_key", REPO_SESSION, False),
    ("api_key", REVIEW_DECIDE, False),
    ("api_key", USER_SCOPE, True),
    ("api_key", INTERACTIVE_ONLY, False),
    ("jwt", REVIEW_DECIDE, False),
    ("jwt", USER_SCOPE, True),
    ("jwt", INTERACTIVE_ONLY, True),
    ("internal", REVIEW_DECIDE, False),
    ("internal", USER_SCOPE, True),
    ("internal", INTERACTIVE_ONLY, False),
])
def test_capabilities(auth_type, cap, expected):
    assert has_capability(_user(auth_type), cap) is expected


def test_unknown_auth_type_denied():
    for cap in ALL_CAPS:
        assert has_capability(_user("some_new_type"), cap) is False


@pytest.mark.parametrize("auth_type,expected", [
    ("session_token", False), ("takeover", False), ("api_key", True),
    ("jwt", False), ("internal", False), ("some_new_type", False),
])
def test_criteria_repo_write_only_for_api_key(auth_type, expected):
    assert has_capability(_user(auth_type), CRITERIA_REPO_WRITE) is expected


def test_criteria_repo_write_denial_is_capability_and_allowlist_and(monkeypatch):
    monkeypatch.setenv("GRAPE_CRITERIA_REPOS", "gitcode:And-ZJ2/my-grape-skills")
    assert criteria_repo_write_denial(
        _user("api_key"), "gitcode:and-zj2/my-grape-skills") == ""
    assert criteria_repo_write_denial(
        _user("api_key"), "gitcode:other/repo") == "CRITERIA_REPO_NOT_ALLOWED"
    assert criteria_repo_write_denial(
        _user("jwt"), "gitcode:and-zj2/my-grape-skills") == "CRITERIA_REPO_WRITE_NOT_GRANTED"
    monkeypatch.delenv("GRAPE_CRITERIA_REPOS", raising=False)
    assert criteria_repo_write_denial(
        _user("api_key"), "gitcode:and-zj2/my-grape-skills") == "CRITERIA_REPO_NOT_ALLOWED"


def test_criteria_repo_write_scope_registered_for_api_key_only():
    assert has_scope(_user("api_key"), REPO_CRITERIA_WRITE) is True
    for t in ("session_token", "takeover", "jwt", "internal"):
        assert has_scope(_user(t), REPO_CRITERIA_WRITE) is False


def test_missing_auth_type_defaults_to_jwt():
    assert has_capability({"id": 1}, USER_SCOPE) is True
    assert has_capability({}, INTERACTIVE_ONLY) is True


class TestUserScopeGuard:

    @pytest.mark.parametrize("auth_type", ["session_token", "takeover", "some_new_type"])
    def test_rejects_non_user_scope(self, auth_type):
        with pytest.raises(HTTPException) as ei:
            require_no_session_token(_user(auth_type))
        assert ei.value.status_code == 403
        detail = ei.value.detail
        assert detail.get("error_code") == "CAPABILITY_REQUIRED"
        assert detail.get("capability") == USER_SCOPE
        assert "user_scope" in detail.get("message", "")

    @pytest.mark.parametrize("auth_type", ["api_key", "jwt", "internal"])
    def test_passes_user_scope(self, auth_type):
        assert require_no_session_token(_user(auth_type))["auth_type"] == auth_type


class TestInteractiveGuard:

    @pytest.mark.parametrize("auth_type", ["session_token", "takeover", "api_key", "internal"])
    def test_rejects_non_jwt(self, auth_type):
        with pytest.raises(HTTPException) as ei:
            require_jwt_only(_user(auth_type))
        assert ei.value.status_code == 403

    def test_passes_jwt(self):
        assert require_jwt_only(_user("jwt"))["auth_type"] == "jwt"


class TestActionScopes:

    def test_knowledge_write_only_for_worker_session(self):
        assert has_scope(_user("session_token"), KNOWLEDGE_WRITE) is True
        for t in ("takeover", "api_key", "jwt", "internal", "some_new_type"):
            assert has_scope(_user(t), KNOWLEDGE_WRITE) is False
        for t in ALL_TYPES:
            assert has_capability(_user(t), USER_SCOPE) is (
                t in ("api_key", "jwt", "internal"))

    def test_worker_session_can_create_pr_push_and_act_on_own_issue(self):
        u = _user("session_token")
        assert has_scope(u, PR_CREATE) is True
        assert has_scope(u, PR_UPDATE) is True
        assert has_scope(u, REPO_PUSH) is True
        assert has_scope(u, REPO_MERGE) is True
        assert has_scope(u, ISSUE_WRITE) is True
        assert has_scope(u, ISSUE_CLOSE) is True

    def test_takeover_cannot_merge_or_close(self):
        u = _user("takeover")
        assert has_scope(u, PR_CREATE) is True
        assert has_scope(u, PR_UPDATE) is False
        assert has_scope(u, REPO_PUSH) is True
        assert has_scope(u, REPO_MERGE) is False
        assert has_scope(u, ISSUE_WRITE) is False
        assert has_scope(u, ISSUE_CLOSE) is False

    @pytest.mark.parametrize("auth_type", ["api_key", "jwt"])
    def test_users_can_merge_but_not_agent_actions(self, auth_type):
        u = _user(auth_type)
        assert has_scope(u, REPO_MERGE) is True
        assert has_scope(u, PR_CREATE) is False

    def test_unknown_type_has_no_scope(self):
        assert has_scope(_user("some_new_type"), PR_CREATE) is False
        assert has_scope(_user("some_new_type"), REPO_MERGE) is False


def test_is_worker_session_only_tk():
    assert is_worker_session(_user("session_token")) is True
    assert is_worker_session(_user("takeover")) is False
    assert is_worker_session(_user("api_key")) is False


def test_is_worker_or_api_key_only_those_channels():
    assert is_worker_or_api_key(_user("session_token")) is True
    assert is_worker_or_api_key(_user("api_key")) is True
    assert is_worker_or_api_key(_user("takeover")) is False
    assert is_worker_or_api_key(_user("jwt")) is False


def test_is_internal_and_is_api_key_helpers():
    assert is_internal(_user("internal")) is True
    assert is_internal(_user("jwt")) is False
    assert is_api_key(_user("api_key")) is True
    assert is_api_key(_user("session_token")) is False


def _sess(auth_type: str = "session_token", repo_key: str = "gitcode:o/r") -> dict:
    u = _user(auth_type)
    u["repo_key"] = repo_key
    return u


def test_session_can_write_repo_matches_bound_repo():
    assert session_can_write_repo(_sess(), "gitcode:o/r") is True
    assert session_can_write_repo(_sess(), "o/r") is True
    assert session_can_write_repo(_sess(), "GITCODE:O/R") is True
    assert session_can_write_repo(_sess("takeover"), "gitcode:o/r") is True


def test_session_can_write_repo_fail_closed():
    assert session_can_write_repo(_sess(), "gitcode:other/repo") is False
    assert session_can_write_repo(_sess(), "github:o/r") is False
    assert session_can_write_repo(_sess(repo_key=""), "gitcode:o/r") is False
    assert session_can_write_repo(_sess(), "") is False
    assert session_can_write_repo(_user("api_key"), "gitcode:o/r") is False
    assert session_can_write_repo(None, "gitcode:o/r") is False


def test_is_jwt_or_api_key_none_defaults_to_jwt():
    assert is_jwt_or_api_key(_user("jwt")) is True
    assert is_jwt_or_api_key(_user("api_key")) is True
    assert is_jwt_or_api_key(_user("internal")) is False
    assert is_jwt_or_api_key(None) is True
