from __future__ import annotations

import src.domains.mgmt.user.repo_ownership as O

import os
import sys

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)

from fastapi.testclient import TestClient

from src.api.deps import require_no_session_token
from src.api.main import app
from src.kernel.session_manager import db, db_lock

client = TestClient(app)
_HEADERS = {"Authorization": "Bearer fake-jwt"}
_OWNER = "owner-a"
_NAME = "testhost-zerohook-7632"


def _cleanup():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM managed_repos WHERE full_name LIKE ?", (f"%{_NAME}%",))
        c.execute("DELETE FROM user_repos WHERE repo_key LIKE ?", (f"%{_NAME}%",))
        db.commit()


def setup_module():
    try:
        from src.api import db_setup
        db_setup.init_database()
    except Exception:
        pass
    _cleanup()
    app.dependency_overrides[require_no_session_token] = lambda: {
        "id": 2, "username": "owner-a", "login_provider": "gitcode"}


def teardown_module():
    app.dependency_overrides.pop(require_no_session_token, None)
    _cleanup()


def _patch_common(monkeypatch):
    monkeypatch.setattr("src.domains.mgmt.user.db.get_webhook_url",
                        lambda: "https://grape.example.com/webhook/gitcode")
    monkeypatch.setattr("src.domains.mgmt.user.repo_ownership._probe_vcs_maintainer",
                        lambda *a, **k: {"state": "pass", "role": "admin", "reason": "",
                                         "provider_name": "", "exc": None})
    monkeypatch.setattr("src.api.session_store.ensure_default_agent_sessions",
                        lambda *a, **k: None)
    monkeypatch.setattr("src.domains.mgmt.routes.repos.with_oauth_token",
                        lambda user, provider, fn, *a, **k: fn("gh_tok" if provider == "github" else "gc_tok"))
    monkeypatch.setattr("src.domains.mgmt.user.db.get_global_github_bot_token", lambda: "")
    monkeypatch.setattr("src.domains.mgmt.user.db.get_global_github_bot_username", lambda: "")
    monkeypatch.setattr("src.domains.mgmt.user.repo_manager.get_user_github_login",
                        lambda token: _OWNER)
    monkeypatch.setattr("src.domains.mgmt.user.repo_manager.get_user_gitcode_login",
                        lambda token: _OWNER)

    def _tok(username, user_id=0, provider="gitcode"):
        return "gh_tok" if provider == "github" else "gc_tok"

    monkeypatch.setattr("src.domains.mgmt.routes.repos.get_user_token_for", _tok)
    monkeypatch.setattr("src.api.deps.get_user_token_for", _tok)
    monkeypatch.setattr("src.domains.mgmt.user.repo_manager.setup_github_webhook",
                        lambda *a, **k: 101)


def _github_req_with_hooks(monkeypatch, hooks_payload, *, hooks_error=None):
    from src.domains.mgmt.user import repo_manager as rm

    def _fake(method, url, token, *a, **kw):
        if method == "POST":
            return {"id": 101}
        if url.endswith("/user"):
            return {"login": _OWNER}
        if url.endswith("/hooks"):
            if hooks_error is not None:
                raise RuntimeError(hooks_error)
            return hooks_payload
        return {"full_name": f"{_OWNER}/{_NAME}",
                "owner": {"login": _OWNER},
                "permissions": {"admin": True}}

    monkeypatch.setattr(rm, "_github_req", _fake)


def test_host_github_repo_with_zero_hooks_succeeds(monkeypatch):
    _patch_common(monkeypatch)
    _github_req_with_hooks(monkeypatch, [])
    r = client.post("/api/repos/host?provider=github",
                    json={"full_name": f"{_OWNER}/{_NAME}"}, headers=_HEADERS)
    assert r.status_code == 200, r.text
    with db_lock:
        row = db.cursor().execute(
            "SELECT webhook_id FROM managed_repos WHERE repo_key=?",
            (f"github:{_OWNER}/{_NAME}",)).fetchone()
    assert row and int(row[0]) == 101


def test_host_github_hooks_query_403_is_actionable_403(monkeypatch):
    _patch_common(monkeypatch)
    _github_req_with_hooks(monkeypatch, None,
                           hooks_error="GitHub API GET /hooks failed (403): Forbidden")
    r = client.post("/api/repos/host?provider=github",
                    json={"full_name": f"{_OWNER}/{_NAME}"}, headers=_HEADERS)
    assert r.status_code == 403, r.text
    detail = r.json()["detail"]
    assert "管理员" in detail["message"] or "权限" in detail["message"]
