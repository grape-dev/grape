import pytest
from unittest.mock import patch
from fastapi.testclient import TestClient

from src.api.main import app
from src.api.deps import get_current_user_or_api_key

UID = 98801
OWNER = "o"
REPO = "hello"
BOT = "bot_tok_123"
STR_IDENT = "IKTREU"


def _override_user(repo_key: str, agent_type: str = "vod"):
    app.dependency_overrides[get_current_user_or_api_key] = lambda: {
        "id": UID, "username": "git_tester", "auth_type": "session_token",
        "agent_type": agent_type, "user_id": 0, "session_key": "s1",
        "repo_key": repo_key}


@pytest.fixture
def gitee_client(monkeypatch):
    _override_user(f"gitee:{OWNER}/{REPO}")
    monkeypatch.setattr("src.domains.mgmt.user.db.get_repo_bot_token",
                        lambda repo_key=None, **k: BOT)
    recorded = []

    def _fake_req(method, url, token="", body=None):
        recorded.append({"method": method, "url": url, "token": token, "body": body})
        if method == "GET" and "/issues/" in url and "/comments" not in url:
            return {"ok": True, "title": "t", "number": url.rstrip("/").rsplit("/", 1)[-1]}
        if method == "POST" and "/comments" in url:
            return {"id": 4242, "body": (body or {}).get("body", "")}
        if method == "GET" and "/comments/" in url:
            return {"id": 4242}
        return {"ok": True, "echo": {"method": method, "url": url, "body": body}}

    monkeypatch.setattr("src.domains.runtime.vcs.providers.gitee.request", _fake_req)
    yield TestClient(app), recorded
    app.dependency_overrides.clear()


@pytest.fixture
def gitcode_client(monkeypatch):
    _override_user(f"gitcode:{OWNER}/{REPO}")
    monkeypatch.setattr("src.domains.mgmt.user.db.get_gitcode_token", lambda *a, **k: BOT)
    recorded = []

    def _fake_req(method, url, token="", body=None):
        recorded.append({"method": method, "url": url, "token": token, "body": body})
        if method == "GET" and "/issues/" in url and "/comments" not in url:
            return {"ok": True, "title": "t"}
        if method == "POST" and "/comments" in url:
            return {"id": 4242, "body": (body or {}).get("body", "")}
        if method == "GET" and "/comments/" in url:
            return {"id": 4242}
        return {"ok": True, "echo": {"method": method, "url": url, "body": body}}

    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req", _fake_req)
    yield TestClient(app), recorded
    app.dependency_overrides.clear()


def test_gitee_string_ident_comment_not_422(gitee_client):
    client, calls = gitee_client
    r = client.post(f"/api/git-repo/{OWNER}/{REPO}/issues/{STR_IDENT}/comments",
                    json={"body": "分析结论：已实现，建议关闭"})
    assert r.status_code == 200, r.text
    assert f"/issues/{STR_IDENT}/comments" in [c["url"] for c in calls if c["method"] == "POST"][-1]


def test_gitee_string_ident_get_issue(gitee_client):
    client, calls = gitee_client
    r = client.get(f"/api/git-repo/{OWNER}/{REPO}/issues/{STR_IDENT}")
    assert r.status_code == 200, r.text
    assert f"/issues/{STR_IDENT}" in calls[-1]["url"]


def test_gitee_string_ident_close_issue(gitee_client, monkeypatch):
    client, calls = gitee_client
    with patch("src.domains.runtime.vcs.api_client.VcsApiClient") as MC:
        MC.return_value.close_issue.return_value = {"state": "closed",
                                                    "number": STR_IDENT}
        r = client.post(f"/api/git-repo/{OWNER}/{REPO}/issues/{STR_IDENT}/close")
    assert r.status_code == 200, r.text
    MC.return_value.close_issue.assert_called_once_with(STR_IDENT)


def test_gitee_string_ident_labels_update(gitee_client):
    client, calls = gitee_client
    r = client.patch(f"/api/git-repo/{OWNER}/{REPO}/issues/{STR_IDENT}",
                     json={"labels": ["resolved"]})
    assert r.status_code == 200, r.text
    assert f"/issues/{STR_IDENT}" in calls[-1]["url"]


def test_gitee_string_ident_pull_get(gitee_client):
    client, calls = gitee_client
    r = client.get(f"/api/git-repo/{OWNER}/{REPO}/pulls/{STR_IDENT}")
    assert r.status_code == 200, r.text
    assert f"/pulls/{STR_IDENT}" in calls[-1]["url"]


def test_gitcode_numeric_ident_regression(gitcode_client):
    client, calls = gitcode_client
    r = client.post(f"/api/git-repo/{OWNER}/{REPO}/issues/123/comments",
                    json={"body": "numeric"})
    assert r.status_code == 200, r.text
    assert "/issues/123/comments" in [c["url"] for c in calls if c["method"] == "POST"][-1]
    r2 = client.get(f"/api/git-repo/{OWNER}/{REPO}/issues/123")
    assert r2.status_code == 200
