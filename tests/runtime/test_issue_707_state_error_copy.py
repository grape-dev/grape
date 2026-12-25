from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from src.api.main import app
from src.api.deps import get_current_user_or_api_key
from src.domains.runtime.vcs.providers import gitcode, github

UID = 70701
OWNER = "o"
REPO = "hello"
BOT = "bot_tok_707"


@pytest.fixture(autouse=True)
def _client(monkeypatch):
    app.dependency_overrides[get_current_user_or_api_key] = lambda: {
        "id": UID, "username": "git_tester", "auth_type": "session_token",
        "agent_type": "vod", "user_id": 0, "session_key": "s1",
        "repo_key": f"gitcode:{OWNER}/{REPO}"}
    yield TestClient(app)
    app.dependency_overrides.clear()


@pytest.fixture(autouse=True)
def _token(monkeypatch):
    monkeypatch.setattr("src.domains.mgmt.user.db.get_gitcode_token", lambda *a, **k: BOT)
    monkeypatch.setattr("src.domains.mgmt.user.db.get_github_token", lambda *a, **k: BOT)


@pytest.fixture
def gitcode_calls(monkeypatch):
    recorded = []

    def _fake_req(method, url, token="", body=None):
        recorded.append({"method": method, "url": url, "body": body})
        return {"ok": True, "echo": {"method": method, "url": url, "body": body}, "title": "t"}

    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req", _fake_req)
    return recorded



@pytest.mark.parametrize("neutral,expected", [
    ("open", "reopen"), ("opened", "reopen"), ("reopen", "reopen"),
    ("closed", "close"), ("close", "close"),
])
def test_gitcode_update_state_translation(neutral, expected):
    payload = gitcode.translate("issues", "update", {"state": neutral}, {})
    assert payload["state"] == expected


@pytest.mark.parametrize("neutral,expected", [
    ("open", "open"), ("opened", "open"), ("reopen", "open"),
    ("closed", "closed"), ("close", "closed"),
])
def test_github_update_state_translation(neutral, expected):
    payload = github.translate("issues", "update", {"state": neutral}, {})
    assert payload["state"] == expected



@pytest.mark.parametrize("bad", ["openn", "invalidvalue", "state", "ALL"])
def test_update_issue_invalid_state_local_400(gitcode_calls, _client, bad):
    resp = _client.patch(
        f"/api/git-repo/{OWNER}/{REPO}/issues/1", json={"state": bad})
    assert resp.status_code == 400
    msg = str(resp.json())
    assert "'state'" in msg
    assert "reopen" in msg and "close" in msg
    assert "state_event" not in msg
    assert gitcode_calls == []



@pytest.mark.parametrize("state,upstream", [
    ("open", "reopen"), ("opened", "reopen"), ("closed", "close"),
])
def test_update_issue_state_alias_translated(gitcode_calls, _client, state, upstream):
    resp = _client.patch(
        f"/api/git-repo/{OWNER}/{REPO}/issues/1", json={"state": state})
    assert resp.status_code == 200
    patch_calls = [c for c in gitcode_calls if c["method"] == "PATCH"]
    assert patch_calls, "PATCH should reach upstream"
    assert patch_calls[-1]["body"]["state"] == upstream


def test_update_issue_state_case_normalized(gitcode_calls, _client):
    resp = _client.patch(
        f"/api/git-repo/{OWNER}/{REPO}/issues/1", json={"state": "Reopen"})
    assert resp.status_code == 200
    patch_calls = [c for c in gitcode_calls if c["method"] == "PATCH"]
    assert patch_calls[-1]["body"]["state"] == "reopen"
