import os
import sys

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ["DEVOPS_DB_PATH"] = os.path.join(ROOT, "data", "test_tko_governance_deny.db")
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

import src.api.git_repo_api as gra
from src.api.main import app
from src.api.db_setup import init_database

init_database()
_client = TestClient(app)

_TAKEOVER_USER = {
    "id": "u-demo",
    "username": "demo",
    "auth_type": "takeover",
    "session_key": "takeover:t-demo",
    "repo_key": "gitcode:example-user/demo",
    "agent_type": "coding",
}

_SESSION_USER = {
    "id": "u-worker",
    "username": "worker",
    "auth_type": "session_token",
    "session_key": "task:t-demo",
    "repo_key": "gitcode:example-user/demo",
    "agent_type": "coding",
}


@pytest.mark.parametrize("method,path", [
    ("PUT", "/api/git-repo/example-user/demo/pulls/1/merge"),
    ("PATCH", "/api/git-repo/example-user/demo/pulls/1"),
    ("POST", "/api/git-repo/example-user/demo/issues/1/close"),
    ("PATCH", "/api/git-repo/example-user/demo/issues/1"),
    ("DELETE", "/api/git-repo/example-user/demo/issues/1/comments/1"),
    ("DELETE", "/api/git-repo/example-user/demo/pulls/1/comments/1"),
    ("POST", "/api/git-repo/example-user/demo/issues"),
    ("POST", "/api/git-repo/example-user/demo/issues/1/artifacts/clean"),
    ("DELETE", "/api/git-repo/example-user/demo/pulls/1/issues/1"),
    ("POST", "/api/git-repo/example-user/demo/labels"),
    ("PATCH", "/api/git-repo/example-user/demo/milestones/1"),
])
def test_takeover_governance_mutations_denied(method, path):
    assert gra._takeover_mutation_allowed(method, path, dict(_TAKEOVER_USER)) is False


@pytest.mark.parametrize("method,path", [
    ("GET", "/api/git-repo/example-user/demo/issues/1"),
    ("GET", "/api/git-repo/example-user/demo/pulls/1/files"),
    ("POST", "/api/git-repo/example-user/demo/pulls"),
    ("POST", "/api/git-repo/example-user/demo/pulls/1/comments"),
    ("PATCH", "/api/git-repo/example-user/demo/pulls/1/comments/1"),
    ("POST", "/api/git-repo/example-user/demo/issues/1/comments"),
    ("PATCH", "/api/git-repo/example-user/demo/issues/1/comments/1"),
])
def test_takeover_work_mutations_allowed(method, path):
    assert gra._takeover_mutation_allowed(method, path, dict(_TAKEOVER_USER)) is True


@pytest.mark.parametrize("method,path", [
    ("PUT", "/api/git-repo/example-user/demo/pulls/1/merge"),
    ("POST", "/api/git-repo/example-user/demo/issues/1/close"),
    ("PATCH", "/api/git-repo/example-user/demo/issues/1"),
    ("PATCH", "/api/git-repo/example-user/demo/pulls/1"),
])
def test_session_token_governance_actions_allowed_by_scope(method, path):
    assert gra._takeover_mutation_allowed(method, path, dict(_SESSION_USER)) is True


def test_takeover_merge_endpoint_returns_403():
    app.dependency_overrides[gra.get_current_user_or_api_key] = lambda: dict(_TAKEOVER_USER)
    app.dependency_overrides[gra._provider] = lambda: "gitcode"
    try:
        r = _client.put("/api/git-repo/example-user/demo/pulls/1/merge", json={"merge_method": "merge"})
    finally:
        app.dependency_overrides.clear()
    assert r.status_code == 403, r.text
    detail = r.json().get("detail") or {}
    assert detail.get("error_code") == "takeover_governance_denied"


def _req(method, path):
    from starlette.requests import Request
    return Request({"type": "http", "method": method, "path": path,
                    "raw_path": path.encode(), "query_string": b"",
                    "headers": [], "scheme": "http", "server": ("test", 80)})


def test_read_does_not_emit_write_audit(monkeypatch):
    calls = []
    monkeypatch.setattr(gra, "_audit_takeover_write", lambda *a: calls.append(a[2]))
    gra._deny_takeover_mutations(_req("GET", "/api/git-repo/example-user/demo/issues"),
                                 dict(_TAKEOVER_USER))
    assert calls == []


def test_allowed_write_emits_one_audit(monkeypatch):
    calls = []
    monkeypatch.setattr(gra, "_audit_takeover_write", lambda *a: calls.append(a[2]))
    gra._deny_takeover_mutations(_req("POST", "/api/git-repo/example-user/demo/pulls"),
                                 dict(_TAKEOVER_USER))
    assert calls == ["allowed"]


def test_finish_pending_blocks_allowed_write(monkeypatch):
    calls = []
    monkeypatch.setattr(gra, "_audit_takeover_write", lambda *a: calls.append(a[2]))
    monkeypatch.setattr("src.domains.runtime.public.takeover_finish_requested_any",
                        lambda _task: True)
    with pytest.raises(HTTPException) as ei:
        gra._deny_takeover_mutations(_req("POST", "/api/git-repo/example-user/demo/pulls"),
                                     dict(_TAKEOVER_USER))
    assert ei.value.status_code == 403
    assert ei.value.detail["error_code"] == "takeover_finish_pending_read_only"
    assert calls == ["denied_finish_pending"]


def test_non_takeover_is_not_blocked_by_governance_guard():
    app.dependency_overrides[gra.get_current_user_or_api_key] = lambda: {
        "id": "u-jwt", "auth_type": "jwt", "username": "demo"}
    app.dependency_overrides[gra._provider] = lambda: "gitcode"
    from starlette.requests import Request
    req = Request({"type": "http", "method": "PUT",
                   "path": "/api/git-repo/example-user/demo/pulls/1/merge",
                   "headers": []})
    gra._deny_takeover_mutations(req, {"auth_type": "jwt"})
    app.dependency_overrides.clear()


def test_session_token_merge_endpoint_denies_self_merge(monkeypatch):
    app.dependency_overrides[gra.get_current_user_or_api_key] = lambda: dict(_SESSION_USER)
    app.dependency_overrides[gra._provider] = lambda: "gitcode"
    monkeypatch.setattr(gra, "_repo_token", lambda *a, **k: "BOT")
    monkeypatch.setattr(gra, "_release_guard_reject", lambda *a, **k: None)
    monkeypatch.setattr(gra, "_fetch_pull_detail", lambda *a, **k: {"issues": [{"number": 1}]})
    monkeypatch.setattr(gra, "_pr_origin_task", lambda *a, **k: str(_SESSION_USER["session_key"]))
    try:
        r = _client.put(
            "/api/git-repo/example-user/demo/pulls/1/merge",
            json={"merge_method": "merge"},
        )
    finally:
        app.dependency_overrides.clear()
    assert r.status_code == 403, r.text
    assert r.json()["detail"]["error_code"] == "agent_self_merge_denied"


def test_session_token_work_mutations_are_allowed(monkeypatch):
    calls = []
    monkeypatch.setattr(gra, "_audit_takeover_write", lambda *a: calls.append(a[2]))
    gra._deny_takeover_mutations(
        _req("POST", "/api/git-repo/example-user/demo/pulls"),
        dict(_SESSION_USER),
    )
    assert calls == ["allowed"]


def test_session_token_delete_comment_is_still_denied(monkeypatch):
    calls = []
    monkeypatch.setattr(gra, "_audit_takeover_write", lambda *a: calls.append(a[2]))
    with pytest.raises(HTTPException) as ei:
        gra._deny_takeover_mutations(
            _req("DELETE", "/api/git-repo/example-user/demo/pulls/1/comments/1"),
            dict(_SESSION_USER),
        )
    assert ei.value.status_code == 403
    assert calls == ["denied"]


def test_user_merge_resolves_user_token(monkeypatch):
    monkeypatch.setattr(
        "src.domains.runtime.vcs.providers.gitcode.user_token",
        lambda username, user_id: "USER_TOKEN_1",
    )
    tok = gra._repo_token(
        "example-user", "demo",
        {"id": "u-1", "username": "demo", "auth_type": "jwt"},
        "gitcode",
    )
    assert str(tok) == "USER_TOKEN_1"


def test_takeover_git_uses_user_token_not_bot(monkeypatch):
    monkeypatch.setattr(gra, "_tk_session_status", lambda _sid: "active")
    monkeypatch.setattr(
        "src.domains.runtime.vcs.providers.gitcode.user_token",
        lambda username, user_id: "USER_TOKEN_TKO",
    )
    monkeypatch.setattr(
        "src.domains.runtime.vcs.providers.gitcode.bot_token",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("bot token must not be used")),
    )
    tok = gra._repo_token("example-user", "demo", dict(_TAKEOVER_USER), "gitcode")
    assert str(tok) == "USER_TOKEN_TKO"


def test_takeover_without_user_token_fails_closed(monkeypatch):
    monkeypatch.setattr(gra, "_tk_session_status", lambda _sid: "active")
    monkeypatch.setattr(
        "src.domains.runtime.vcs.providers.gitcode.user_token",
        lambda username, user_id: "",
    )
    with pytest.raises(HTTPException) as ei:
        gra._repo_token("example-user", "demo", dict(_TAKEOVER_USER), "gitcode")
    assert ei.value.status_code == 424
    assert ei.value.detail["error_code"] == "TAKEOVER_USER_TOKEN_REQUIRED"

def test_worker_session_prefers_bot_token(monkeypatch):
    monkeypatch.setattr(
        "src.domains.runtime.vcs.providers.gitcode.bot_token",
        lambda *_a, **_k: "BOT_TOKEN_1",
    )
    monkeypatch.setattr(
        "src.domains.runtime.vcs.providers.gitcode.user_token",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("user token must not be preferred over bot")),
    )
    tok = gra._repo_token("example-user", "demo", dict(_SESSION_USER), "gitcode")
    assert str(tok) == "BOT_TOKEN_1"


def test_worker_session_falls_back_to_user_token_without_bot(monkeypatch):
    monkeypatch.setattr(
        "src.domains.runtime.vcs.providers.gitcode.bot_token",
        lambda *_a, **_k: "",
    )
    monkeypatch.setattr(
        "src.domains.runtime.vcs.providers.gitcode.user_token",
        lambda *_a, **_k: "USER_TOKEN_TK",
    )
    tok = gra._repo_token("example-user", "demo", dict(_SESSION_USER), "gitcode")
    assert str(tok) == "USER_TOKEN_TK"
