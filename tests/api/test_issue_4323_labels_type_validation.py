import json
import pathlib

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from src.api.main import app
from src.api.deps import get_current_user_or_api_key
from src.api.git_repo_api import IssueUpdateBody

UID = 43231
OWNER = "o"
REPO = "hello"
BOT = "bot_tok_4323"


@pytest.fixture(autouse=True)
def _client(monkeypatch):
    app.dependency_overrides[get_current_user_or_api_key] = \
        lambda: {"id": UID, "username": "labels_type_tester", "auth_type": "session_token",
                 "agent_type": "vod", "user_id": 0, "session_key": "s1",
                 "repo_key": f"gitcode:{OWNER}/{REPO}"}
    monkeypatch.setattr("src.domains.mgmt.user.db.get_gitcode_token", lambda *a, **k: BOT)
    monkeypatch.setattr("src.domains.mgmt.user.db.get_github_token", lambda *a, **k: BOT)
    yield TestClient(app)
    app.dependency_overrides.clear()


def _override_user(repo_key: str):
    app.dependency_overrides[get_current_user_or_api_key] = lambda: {
        "id": UID, "username": "labels_type_tester", "auth_type": "session_token",
        "agent_type": "vod", "user_id": 0, "session_key": "s1",
        "repo_key": repo_key}


@pytest.fixture
def gitcode_calls(monkeypatch):
    recorded = []

    def _fake_req(method, url, token="", body=None):
        recorded.append({"method": method, "url": url, "token": token, "body": body})
        return {"ok": True, "echo": {"method": method, "url": url, "body": body},
                "title": "t"}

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



def test_model_accepts_string_array():
    assert IssueUpdateBody(labels=["bug", "P1"]).labels == ["bug", "P1"]


def test_model_empty_sentinel_unchanged():
    assert IssueUpdateBody(labels="").labels is None
    assert IssueUpdateBody(labels=None).labels is None
    assert IssueUpdateBody().labels is None
    assert IssueUpdateBody(labels=[]).labels == []


def test_model_rejects_string_labels():
    with pytest.raises(ValidationError) as ei:
        IssueUpdateBody(labels="onboarding,spec-ready,triaged")
    assert "'labels'" in str(ei.value)
    assert "array of strings" in str(ei.value)


def test_model_rejects_non_string_array_items():
    with pytest.raises(ValidationError):
        IssueUpdateBody(labels=["bug", 123])
    with pytest.raises(ValidationError):
        IssueUpdateBody(labels=["bug", None])



def _labels_branches(prop: dict) -> list:
    branches = prop.get("anyOf") or [prop]
    return [b for b in branches if isinstance(b, dict)]


def test_model_schema_labels_array_only():
    prop = IssueUpdateBody.model_json_schema()["properties"]["labels"]
    types = {b.get("type") for b in _labels_branches(prop)}
    assert types == {"array", "null"}, prop
    for b in _labels_branches(prop):
        if b.get("type") == "array":
            assert b["items"]["type"] == "string"


def test_shipped_openapi_json_labels_array_only():
    root = pathlib.Path(__file__).resolve().parents[2]
    doc = json.loads((root / "src/api/frontend/shell/openapi.json").read_text(encoding="utf-8"))
    prop = doc["components"]["schemas"]["IssueUpdateBody"]["properties"]["labels"]
    types = {b.get("type") for b in _labels_branches(prop)}
    assert types == {"array", "null"}, prop
    assert "array of strings" in prop["description"]



@pytest.mark.parametrize("bad", [
    "onboarding,spec-ready,triaged",
    "bug",
    123,
    True,
    {"name": "bug"},
])
def test_issues_update_labels_non_array_rejected_422(gitcode_calls, _client, bad):
    r = _client.patch(f"/api/git-repo/{OWNER}/{REPO}/issues/7", json={"labels": bad})
    assert r.status_code == 422
    detail = str(r.json())
    assert "'labels'" in detail
    assert "array of strings" in detail
    assert gitcode_calls == []


def test_issues_update_labels_array_with_non_string_rejected_422(gitcode_calls, _client):
    r = _client.patch(f"/api/git-repo/{OWNER}/{REPO}/issues/7",
                      json={"labels": ["bug", 123]})
    assert r.status_code == 422
    assert "array of strings" in str(r.json())
    assert gitcode_calls == []


def test_issues_update_bad_labels_with_other_fields_atomic_reject(gitcode_calls, _client):
    r = _client.patch(f"/api/git-repo/{OWNER}/{REPO}/issues/7",
                      json={"state": "close", "labels": "bug,P1"})
    assert r.status_code == 422
    assert gitcode_calls == []


def test_github_issues_update_labels_string_rejected_422(github_calls, _client):
    _override_user(f"github:{OWNER}/{REPO}")
    r = _client.patch(f"/api/git-repo/{OWNER}/{REPO}/issues/7",
                      json={"labels": "bug,P1"})
    assert r.status_code == 422
    assert github_calls == []



def test_gitcode_issues_update_labels_array_joined(gitcode_calls, _client):
    r = _client.patch(f"/api/git-repo/{OWNER}/{REPO}/issues/7",
                      json={"labels": ["bug", "P1"]})
    assert r.status_code == 200
    last = gitcode_calls[-1]
    assert last["method"] == "PATCH"
    assert last["body"]["labels"] == "bug,P1"


def test_github_issues_update_labels_array_forwarded(github_calls, _client):
    _override_user(f"github:{OWNER}/{REPO}")
    r = _client.patch(f"/api/git-repo/{OWNER}/{REPO}/issues/7",
                      json={"labels": ["bug", "P1"]})
    assert r.status_code == 200
    assert github_calls[-1]["body"]["labels"] == ["bug", "P1"]


def test_issues_update_labels_empty_array_omitted_from_payload(gitcode_calls, _client):
    r = _client.patch(f"/api/git-repo/{OWNER}/{REPO}/issues/7", json={"labels": []})
    assert r.status_code == 200
    assert "labels" not in gitcode_calls[-1]["body"]


def test_gitcode_pulls_update_labels_denied_before_upstream(gitcode_calls, _client):
    r = _client.patch(f"/api/git-repo/{OWNER}/{REPO}/pulls/9", json={"labels": "bug,P1"})
    assert r.status_code == 403
    assert r.json()["detail"]["error_code"] == "session_token_scope_denied"
    assert gitcode_calls == []
