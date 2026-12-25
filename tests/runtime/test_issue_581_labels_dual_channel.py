import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from src.api.main import app
from src.api.deps import get_current_user_or_api_key
from src.api.git_repo_api import IssueUpdateBody, PRUpdateBody, _normalize_labels, _provider_labels

UID = 98758
OWNER = "o"
REPO = "hello"
BOT = "bot_tok_123"


@pytest.fixture(autouse=True)
def _client(monkeypatch):
    app.dependency_overrides[get_current_user_or_api_key] = \
        lambda: {"id": UID, "username": "labels_tester", "auth_type": "session_token",
                 "agent_type": "vod", "user_id": 0, "session_key": "s1",
                 "repo_key": f"gitcode:{OWNER}/{REPO}"}
    monkeypatch.setattr("src.domains.mgmt.user.db.get_gitcode_token", lambda *a, **k: BOT)
    monkeypatch.setattr("src.domains.mgmt.user.db.get_github_token", lambda *a, **k: BOT)
    yield TestClient(app)
    app.dependency_overrides.clear()


def _override_user(repo_key: str):
    app.dependency_overrides[get_current_user_or_api_key] = lambda: {
        "id": UID, "username": "labels_tester", "auth_type": "session_token",
        "agent_type": "vod", "user_id": 0, "session_key": "s1",
        "repo_key": repo_key}


@pytest.fixture
def gitcode_calls(monkeypatch):
    recorded = []

    def _fake_req(method, url, token="", body=None):
        recorded.append({"method": method, "url": url, "token": token, "body": body})
        return {"ok": True, "echo": {"method": method, "url": url, "body": body}}

    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req", _fake_req)
    return recorded


@pytest.fixture
def github_calls(monkeypatch):
    recorded = []

    def _fake_gh_req(method, url, token="", body=None):
        recorded.append({"method": method, "url": url, "token": token, "body": body})
        return {"ok": True, "echo": {"method": method, "url": url, "body": body}}

    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._github_req", _fake_gh_req)
    return recorded



def test_normalize_labels_str_splits_and_strips():
    assert _normalize_labels("bug, P1 , triaged") == ["bug", "P1", "triaged"]


def test_normalize_labels_list_coerces_and_strips():
    assert _normalize_labels(["bug", " P1 ", ""]) == ["bug", "P1"]


def test_normalize_labels_empty_variants():
    assert _normalize_labels("") == ""
    assert _normalize_labels(None) == ""
    assert _normalize_labels([]) == ""
    assert _normalize_labels(", ,") == ""


def test_normalize_labels_drops_empty_items_between_commas():
    assert _normalize_labels("bug,,P1,") == ["bug", "P1"]



def test_provider_labels_github_string_to_array():
    assert _provider_labels("github", "bug,P1") == ["bug", "P1"]


def test_provider_labels_github_array_passthrough():
    assert _provider_labels("github", ["bug", "P1"]) == ["bug", "P1"]


def test_provider_labels_gitcode_string_passthrough():
    assert _provider_labels("gitcode", "bug,P1") == "bug,P1"


def test_provider_labels_gitcode_list_joined():
    assert _provider_labels("gitcode", ["bug", "P1"]) == "bug,P1"


def test_provider_labels_empty_passthrough():
    assert _provider_labels("github", "") == ""
    assert _provider_labels("gitcode", []) == ""




def test_github_issues_update_labels_array_direct(github_calls, _client):
    _override_user(f"github:{OWNER}/{REPO}")
    r = _client.patch(f"/api/git-repo/{OWNER}/{REPO}/issues/7", json={"labels": ["bug", "P1"]})
    assert r.status_code == 200
    assert github_calls[-1]["body"]["labels"] == ["bug", "P1"]


def test_github_pulls_update_labels_denied_before_upstream(github_calls, _client):
    _override_user(f"github:{OWNER}/{REPO}")
    r = _client.patch(f"/api/git-repo/{OWNER}/{REPO}/pulls/9", json={"labels": "bug,P1"})
    assert r.status_code == 403
    assert r.json()["detail"]["error_code"] == "session_token_scope_denied"
    assert github_calls == []


def test_github_pulls_update_title_only_no_issue_call(github_calls, _client):
    _override_user(f"github:{OWNER}/{REPO}")
    r = _client.patch(f"/api/git-repo/{OWNER}/{REPO}/pulls/9", json={"title": "t"})
    assert r.status_code == 200
    assert all("/issues/" not in c["url"] for c in github_calls)
    assert github_calls[-1]["method"] == "PATCH"
    assert github_calls[-1]["body"] == {"title": "t"}


def test_github_empty_labels_omitted_from_payload(github_calls, _client):
    _override_user(f"github:{OWNER}/{REPO}")
    r = _client.patch(f"/api/git-repo/{OWNER}/{REPO}/issues/7", json={"labels": []})
    assert r.status_code == 200
    assert "labels" not in github_calls[-1]["body"]



def test_gitcode_pulls_update_labels_denied_before_upstream(gitcode_calls, _client):
    r = _client.patch(f"/api/git-repo/{OWNER}/{REPO}/pulls/9", json={"labels": "bug,P1"})
    assert r.status_code == 403
    assert r.json()["detail"]["error_code"] == "session_token_scope_denied"
    assert gitcode_calls == []


def test_gitcode_issues_update_labels_list_joined(gitcode_calls, _client):
    r = _client.patch(f"/api/git-repo/{OWNER}/{REPO}/issues/7", json={"labels": ["bug", "P1"]})
    assert r.status_code == 200
    assert gitcode_calls[-1]["body"]["labels"] == "bug,P1"



def test_models_labels_type_acceptance():
    assert IssueUpdateBody(labels=["bug", "P1"]).labels == ["bug", "P1"]
    assert IssueUpdateBody(labels="").labels is None
    with pytest.raises(ValidationError):
        IssueUpdateBody(labels="bug")
    assert PRUpdateBody(labels="bug").labels == "bug"
    assert PRUpdateBody(labels=["bug", "P1"]).labels == ["bug", "P1"]


def test_model_rejects_other_types():
    with pytest.raises(ValidationError):
        IssueUpdateBody(labels=123)
    with pytest.raises(ValidationError):
        IssueUpdateBody(labels=["bug", 123])
    with pytest.raises(ValidationError):
        PRUpdateBody(labels=["bug", 123])
