"""Issue #6025：会话 token 下 `pulls update` 的受限写通道与结构化 403。

缺陷：PATCH /{owner}/{repo}/pulls/{n} 未登记到会话 token 写 allowlist，coding
runbook 却把 `pulls update` 列为可执行可选步骤 → agent 照文档执行必然 403。

验收：
- 会话 token 仅改 body/title/labels 时受限通道放行；
- 含 state 等敏感字段时仍拒绝，且 403 返回结构化 reason/required_credential/next_step；
- 接管 token（tko_）不随 tk_ 一并放开该动作。
"""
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

    def test_title_and_labels_allowed_without_state(self, monkeypatch):
        captured = []
        _override(_SESSION_USER)
        _patch_session_guards(monkeypatch, captured)
        try:
            r = _client.patch(_BODY_URL,
                              json={"title": "new title", "labels": "auto-pr"})
        finally:
            app.dependency_overrides.clear()
        assert r.status_code == 200, r.text
        assert captured[-1]["title"] == "new title"
        assert captured[-1]["labels"] == "auto-pr"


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
        assert detail["error_code"] == "session_token_scope_limited"
        assert detail["reason"] == "session_token_scope_limited"
        assert detail["required_credential"] == "user_level"
        assert detail["next_step"]


def test_generic_agent_denial_carries_structured_next_step(monkeypatch):
    """未登记的治理写仍返回结构化原因与可执行下一步（不再只有裸报错）。"""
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