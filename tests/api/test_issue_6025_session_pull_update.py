import os
import sys

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_issue_6025.db"))
os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")

import pytest
from fastapi.testclient import TestClient

import src.api.git_repo_api as gra
from src.api.main import app
from src.api.db_setup import init_database

init_database()
_client = TestClient(app)

_SESSION_USER = {
    "id": "u-worker",
    "username": "worker",
    "auth_type": "session_token",
    "session_key": "task:t-6025",
    "repo_key": "gitcode:example-user/demo",
    "agent_type": "coding",
}
_TAKEOVER_USER = {
    "id": "u-takeover",
    "username": "takeover",
    "auth_type": "takeover",
    "session_key": "takeover:t-6025",
    "repo_key": "gitcode:example-user/demo",
    "agent_type": "coding",
}

_BODY_URL = "/api/git-repo/example-user/demo/pulls/1"


def _override(user):
    app.dependency_overrides[gra.get_current_user_or_api_key] = lambda: dict(user)
    app.dependency_overrides[gra._provider] = lambda: "gitcode"


def _patch_session_guards(monkeypatch, captured=None):
    monkeypatch.setattr(gra, "_capability_guard", lambda *a, **k: None)
    monkeypatch.setattr(gra, "_release_guard_reject", lambda *a, **k: None)
    monkeypatch.setattr(gra, "_repo_token", lambda *a, **k: "BOT")

    def _fake_vcs(provider, method, url, token=None, payload=None, *a, **k):
        if captured is not None and payload is not None:
            captured.append(payload)
        return {"number": 1, "title": (payload or {}).get("title", "t"),
                "body": (payload or {}).get("body", "")}

    monkeypatch.setattr(gra, "_vcs_req", _fake_vcs)



def _wire_real_guard_chain(monkeypatch, tmp_path, pr_detail, captured=None):
    import sqlite3

    from src.kernel import session_manager as _sm

    db_file = tmp_path / "sessions.db"
    conn = sqlite3.connect(str(db_file))
    try:
        conn.execute("CREATE TABLE agent_tasks (id TEXT PRIMARY KEY, issue_id TEXT, env_extra TEXT DEFAULT '{}')")
        conn.execute("INSERT INTO agent_tasks (id, issue_id) "
                     "VALUES ('task:t-6025', '#6025')")
        conn.commit()
    finally:
        conn.close()
    monkeypatch.setattr(_sm, "_db_path", str(db_file))

    def _fake_vcs(provider, method, url, token=None, payload=None, *a, **k):
        if method == "GET":
            return dict(pr_detail)
        if captured is not None and payload is not None:
            captured.append(payload)
        return {"number": (pr_detail or {}).get("number", 1),
                "title": (payload or {}).get("title", "t"),
                "body": (payload or {}).get("body", "")}

    monkeypatch.setattr(gra, "_vcs_req", _fake_vcs)
    monkeypatch.setattr(gra, "_repo_token", lambda *a, **k: "BOT")


class TestChainBindingRealGuards:

    def test_in_chain_pr_update_succeeds_via_real_guards(self, monkeypatch, tmp_path):
        captured = []
        _override(_SESSION_USER)
        _wire_real_guard_chain(
            monkeypatch, tmp_path, pr_detail={"number": 1, "issues": [{"number": 6025}]},
            captured=captured)
        try:
            r = _client.patch(_BODY_URL, json={"body": "## 概述\n\n更新 Issue #6025 描述"})
        finally:
            app.dependency_overrides.clear()
        assert r.status_code == 200, r.text
        assert captured and captured[-1]["body"].startswith("## 概述")
        assert "state" not in captured[-1]

    def test_in_chain_pr_title_update_succeeds_via_real_guards(self, monkeypatch, tmp_path):
        captured = []
        _override(_SESSION_USER)
        _wire_real_guard_chain(
            monkeypatch, tmp_path, pr_detail={"number": 1, "issues": [{"number": 6025}]},
            captured=captured)
        try:
            r = _client.patch(_BODY_URL, json={"title": "feat: #6025 标题更新"})
        finally:
            app.dependency_overrides.clear()
        assert r.status_code == 200, r.text
        assert captured and captured[-1]["title"] == "feat: #6025 标题更新"

    def test_foreign_pr_rejected_409_before_upstream_write(self, monkeypatch, tmp_path):
        captured = []
        _override(_SESSION_USER)
        _wire_real_guard_chain(
            monkeypatch, tmp_path, pr_detail={"number": 1, "issues": [{"number": 9999}]},
            captured=captured)
        try:
            r = _client.patch(_BODY_URL, json={"title": "hijack title"})
        finally:
            app.dependency_overrides.clear()
        assert r.status_code == 409, r.text
        detail = r.json()["detail"]
        assert detail["error_code"] == "ISSUE_ASSERT_MISMATCH"
        assert "6025" in detail["message"]
        assert captured == []

    def test_foreign_pr_with_body_fallback_binding_rejected(self, monkeypatch, tmp_path):
        captured = []
        _override(_SESSION_USER)
        _wire_real_guard_chain(
            monkeypatch, tmp_path,
            pr_detail={"number": 1, "issues": [], "body": "PR body refs Issue #9999"},
            captured=captured)
        try:
            r = _client.patch(_BODY_URL, json={"title": "renamed by agent"})
        finally:
            app.dependency_overrides.clear()
        assert r.status_code == 409, r.text
        assert r.json()["detail"]["error_code"] == "ISSUE_ASSERT_MISMATCH"
        assert captured == []


class TestUserCredentialStateRegression:

    @pytest.mark.parametrize("auth_type", ["jwt", "api_key"])
    def test_user_level_state_update_still_succeeds(self, monkeypatch, tmp_path, auth_type):
        captured = []
        _override({"id": "u-human", "username": "demo", "auth_type": auth_type})
        _wire_real_guard_chain(
            monkeypatch, tmp_path, pr_detail={"number": 1, "issues": [{"number": 6025}]},
            captured=captured)
        try:
            r = _client.patch(_BODY_URL, json={"body": "user edits", "state": "closed"})
        finally:
            app.dependency_overrides.clear()
        assert r.status_code == 200, r.text
        assert captured and captured[-1].get("state") == "closed"


def test_agent_pull_update_denied_fields_rejects_unknown_field():
    class _Stub:
        def model_dump(self, exclude_defaults=True):
            return {"title": "t", "body": "b", "unknown_future_field": "x"}

    assert gra._agent_pull_denied_fields(_Stub()) == ["unknown_future_field"]


def test_agent_pull_update_denied_fields_allows_whitelisted():
    class _Stub:
        def model_dump(self, exclude_defaults=True):
            return {"title": "t", "body": "b", "state": "closed"}

    assert gra._agent_pull_denied_fields(_Stub()) == []


class TestSessionTokenPullUpdateAllowlist:
    def test_patch_pull_is_registered_for_session_token(self):
        assert gra._takeover_mutation_allowed("PATCH", _BODY_URL, dict(_SESSION_USER)) is True

    def test_takeover_cannot_patch_pull(self):
        assert gra._takeover_mutation_allowed("PATCH", _BODY_URL, dict(_TAKEOVER_USER)) is False

    def test_takeover_endpoint_stays_403(self):
        _override(_TAKEOVER_USER)
        try:
            r = _client.patch(_BODY_URL, json={"body": "x"})
        finally:
            app.dependency_overrides.clear()
        assert r.status_code == 403, r.text
        assert r.json()["detail"]["error_code"] == "takeover_governance_denied"


class TestSessionTokenPullBodyOnly:
    def test_body_update_succeeds_and_forwards_body(self, monkeypatch):
        captured = []
        _override(_SESSION_USER)
        _patch_session_guards(monkeypatch, captured)
        try:
            r = _client.patch(_BODY_URL, json={"body": "## 概述\n\n自动实现 Issue #6025"})
        finally:
            app.dependency_overrides.clear()
        assert r.status_code == 200, r.text
        assert captured and captured[-1]["body"] == "## 概述\n\n自动实现 Issue #6025"
        assert "state" not in captured[-1]

    def test_title_allowed_without_state(self, monkeypatch):
        captured = []
        _override(_SESSION_USER)
        _patch_session_guards(monkeypatch, captured)
        try:
            r = _client.patch(_BODY_URL, json={"title": "new title"})
        finally:
            app.dependency_overrides.clear()
        assert r.status_code == 200, r.text
        assert captured[-1]["title"] == "new title"
        assert "labels" not in captured[-1]


class TestSessionTokenPullStateDenied:
    @pytest.mark.parametrize("state", ["closed", "open"])
    def test_state_is_rejected_with_structured_detail(self, monkeypatch, state):
        _override(_SESSION_USER)
        _patch_session_guards(monkeypatch)
        try:
            r = _client.patch(_BODY_URL, json={"body": "x", "state": state})
        finally:
            app.dependency_overrides.clear()
        assert r.status_code == 403, r.text
        detail = r.json()["detail"]
        assert detail["error_code"] == "session_token_scope_denied"
        assert detail["reason"] == "session_token_scope_denied"
        assert detail["required_credential"] == "user_level"
        assert detail["next_step"]


def test_generic_agent_denial_carries_structured_next_step(monkeypatch):
    monkeypatch.setattr(gra, "_audit_takeover_write", lambda *a: None)
    req = gra.Request({"type": "http", "method": "DELETE",
                       "path": "/api/git-repo/example-user/demo/pulls/1/comments/1",
                       "headers": []})
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as ei:
        gra._deny_takeover_mutations(req, dict(_SESSION_USER))
    assert ei.value.status_code == 403
    detail = ei.value.detail
    assert detail["required_credential"] == "user_level"
    assert detail["next_step"]
