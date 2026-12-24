import os, sys

os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db"))

import pytest
from fastapi.testclient import TestClient
from src.api.main import app
from src.api.deps import get_current_user_or_api_key, require_no_session_token
from fastapi import HTTPException


def _user(auth_type: str, repo_key: str = "gitcode:o/r") -> dict:
    base = {"id": 1, "username": "tester", "auth_type": auth_type,
            "token": "x", "token_type": "session_token" if auth_type == "session_token" else ("api_key" if auth_type == "api_key" else "jwt")}
    if auth_type == "session_token":
        base.update({"session_key": "s1", "agent_type": "vod", "repo_key": repo_key})
    return base


class TestRequireNoSessionTokenUnit:

    def test_rejects_session(self):
        with pytest.raises(HTTPException) as ei:
            require_no_session_token(_user("session_token"))
        assert ei.value.status_code == 403

    def test_passes_api_key(self):
        u = require_no_session_token(_user("api_key"))
        assert u["auth_type"] == "api_key"

    def test_passes_jwt(self):
        u = require_no_session_token(_user("jwt"))
        assert u["auth_type"] == "jwt"


class TestDClassEndpoints:

    @pytest.mark.parametrize("path", [
        "/api/auth/profile",
        "/api/chat/conversations",
        "/api/agents/vod/o/r",
    ])
    def test_session_rejected(self, path):
        app.dependency_overrides[get_current_user_or_api_key] = lambda: _user("session_token")
        try:
            r = TestClient(app).get(path, headers={"Authorization": "Bearer tk_x"})
        finally:
            app.dependency_overrides.clear()
        assert r.status_code == 403, f"{path} session 应 403 实 {r.status_code}"

    @pytest.mark.parametrize("path", ["/api/skills", "/api/repos/member", "/api/repos/managed"])
    def test_session_allowed_on_dual_listing(self, path):
        app.dependency_overrides[get_current_user_or_api_key] = lambda: _user("session_token")
        try:
            r = TestClient(app).get(path, headers={"Authorization": "Bearer tk_x"})
        finally:
            app.dependency_overrides.clear()
        assert r.status_code != 403, f"{path} 是 dual，session 不应被守卫拦截（实 {r.status_code}）"

    @pytest.mark.parametrize("path", [
        "/api/skills",
        "/api/skills/by-id/1",
        "/api/repos/managed",
        "/api/auth/profile",
        "/api/chat/conversations",
    ])
    @pytest.mark.parametrize("auth_type", ["api_key", "jwt"])
    def test_non_session_allowed_by_guard(self, path, auth_type):
        app.dependency_overrides[get_current_user_or_api_key] = lambda _t=auth_type: _user(_t)
        try:
            r = TestClient(app).get(path, headers={"Authorization": "Bearer x"})
        finally:
            app.dependency_overrides.clear()
        assert r.status_code != 403, f"{path} {auth_type} 不应被守卫 403"


class TestNonDClassEndpoints:

    @pytest.mark.parametrize("path", [
        "/api/tasks/mine",
        "/api/issues/o/r",
        "/api/knowledge",
    ])
    def test_session_allowed(self, path):
        app.dependency_overrides[get_current_user_or_api_key] = lambda: _user("session_token")
        try:
            r = TestClient(app).get(path, headers={"Authorization": "Bearer tk_x"})
        finally:
            app.dependency_overrides.clear()
        assert r.status_code != 403, f"{path} session 不应 403 实 {r.status_code}"


class TestScenesScope:

    @pytest.mark.parametrize("path", ["/api/scenes", "/api/scenes/with-pipeline", "/api/scenes/market"])
    def test_scenes_read_session_allowed(self, path):
        app.dependency_overrides[get_current_user_or_api_key] = lambda: _user("session_token")
        try:
            r = TestClient(app).get(path, headers={"Authorization": "Bearer tk_x"})
        finally:
            app.dependency_overrides.clear()
        assert r.status_code != 403, f"{path} 是 dual（只读），session 不应被守卫拦（实 {r.status_code}）"

    def test_scenes_detail_session_allowed(self):
        app.dependency_overrides[get_current_user_or_api_key] = lambda: _user("session_token")
        try:
            r = TestClient(app).get("/api/scenes/default", headers={"Authorization": "Bearer tk_x"})
        finally:
            app.dependency_overrides.clear()
        assert r.status_code != 403

    def test_scenes_write_session_still_forbidden(self):
        app.dependency_overrides[get_current_user_or_api_key] = lambda: _user("session_token")
        try:
            r = TestClient(app).post("/api/scenes", json={}, headers={"Authorization": "Bearer tk_x"})
        finally:
            app.dependency_overrides.clear()
        assert r.status_code == 403
