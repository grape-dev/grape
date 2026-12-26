
import json

import pytest

from fastapi.testclient import TestClient

from src.api.deps import get_current_user_or_api_key
from src.api.main import app
from src.domains.mgmt.user.repo_manager import UpstreamAPIError

UID = 98731
OWNER = "o"
REPO = "hello"
BOT = "bot_tok_3311"
BASE = f"/api/git-repo/{OWNER}/{REPO}"

NOTE_HEADER = "X-Grape-Contents-Note"

DIR_ENTRIES = [
    {"type": "dir", "name": "api", "path": "src/api", "sha": "sha-api"},
    {"type": "file", "name": "main.py", "path": "src/main.py", "sha": "sha-main"},
]
ROOT_ENTRIES = [
    {"type": "dir", "name": "src", "path": "src", "sha": "tree-src"},
    {"type": "file", "name": "README.md", "path": "README.md", "sha": "blob-readme"},
]
FILE_OBJECT = {
    "type": "file", "name": "README.md", "path": "README.md", "size": 5,
    "sha": "blob-readme", "encoding": "base64", "content": "aGVsbG8=",
}

TREE_ROOT = {"tree": [
    {"type": "tree", "name": "src", "path": "src", "mode": "040000", "sha": "tree-src"},
    {"type": "tree", "name": "hollow", "path": "hollow", "mode": "040000", "sha": "tree-hollow"},
    {"type": "blob", "name": "README.md", "path": "README.md", "mode": "100644", "sha": "blob-readme"},
]}
TREE_SRC = {"tree": [
    {"type": "blob", "name": "main.py", "path": "src/main.py", "mode": "100644", "sha": "sha-main"},
]}
TREE_HOLLOW = {"tree": []}


class _Upstream:

    def __init__(self):
        self.calls = []
        self.probe_status = None

    def __call__(self, method, url, token="", body=None):
        self.calls.append({"method": method, "url": url, "token": token, "body": body})
        path = url.split("?")[0]
        if path.endswith("/git/trees/tree-root"):
            return TREE_ROOT
        if path.endswith("/git/trees/tree-src"):
            return TREE_SRC
        if path.endswith("/git/trees/tree-hollow"):
            return TREE_HOLLOW
        if path.endswith("/git/trees/") or "/git/trees/" in path:
            raise UpstreamAPIError(method, url, 404, '{"message":"tree not found"}')
        if "/commits" in path:
            if self.probe_status is not None:
                raise UpstreamAPIError(method, url, self.probe_status, '{"message":"probe failed"}')
            return [{"sha": "c0ffee", "commit": {"tree": {"sha": "tree-root"}, "message": "m"}}]
        if path.endswith("/branches"):
            return [{"name": "main"}]
        if "/contents/" in path:
            has_ref = "ref=" in url
            if path.endswith("/contents/"):
                return ROOT_ENTRIES
            if path.endswith("/contents/README.md"):
                return FILE_OBJECT
            if path.endswith("/contents/src"):
                return [] if has_ref else DIR_ENTRIES
            if path.endswith("/contents/src/"):
                return DIR_ENTRIES
            if path.endswith("/contents/hollow") or path.endswith("/contents/hollow/"):
                return []
            if path.endswith("/contents/no-such") or path.endswith("/contents/no-such/"):
                return []
            if path.endswith("/contents/README.md/sub") or path.endswith("/contents/README.md/sub/"):
                return []
            raise UpstreamAPIError(method, url, 404, '{"message":"Not Found"}')
        raise AssertionError(f"unexpected upstream call: {url}")

    def urls(self):
        return [c["url"] for c in self.calls]

    def contents_urls(self):
        return [u for u in self.urls() if "/contents" in u]


@pytest.fixture(autouse=True)
def _client(monkeypatch):
    app.dependency_overrides[get_current_user_or_api_key] = \
        lambda: {"id": UID, "username": "git_tester", "auth_type": "session_token",
                 "agent_type": "vod", "user_id": 0, "session_key": "s1",
                 "repo_key": f"gitcode:{OWNER}/{REPO}"}
    monkeypatch.setattr("src.domains.mgmt.user.db.get_gitcode_token", lambda *a, **k: BOT)
    monkeypatch.setattr("src.domains.mgmt.user.db.get_github_token", lambda *a, **k: BOT)
    yield TestClient(app)
    app.dependency_overrides.clear()


@pytest.fixture
def upstream(monkeypatch):
    fake = _Upstream()
    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req", fake)
    return fake


class _GithubUpstream:

    def __init__(self):
        self.calls = []

    def __call__(self, method, url, token="", body=None):
        self.calls.append({"method": method, "url": url, "token": token, "body": body})
        path = url.split("?")[0]
        if path.endswith("/commits/main"):
            return {"sha": "gh-c0ffee", "commit": {"tree": {"sha": "gh-tree-root"}}}
        if path.endswith("/git/trees/gh-tree-root"):
            return TREE_ROOT
        if "/git/trees/" in path:
            raise UpstreamAPIError(method, url, 404, '{"message":"tree not found"}')
        if "/contents/" in path:
            has_ref = "ref=" in url
            if path.endswith("/contents/src"):
                return [] if has_ref else DIR_ENTRIES
            if path.endswith("/contents/src/"):
                return DIR_ENTRIES
            if path.endswith("/contents/no-such") or path.endswith("/contents/no-such/"):
                return []
            raise UpstreamAPIError(method, url, 404, '{"message":"Not Found"}')
        raise AssertionError(f"unexpected github upstream call: {url}")

    def urls(self):
        return [c["url"] for c in self.calls]


@pytest.fixture
def github_upstream(monkeypatch):
    fake = _GithubUpstream()
    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._github_req", fake)
    return fake


def _use_github_provider():
    app.dependency_overrides[get_current_user_or_api_key] = \
        lambda: {"id": UID, "username": "git_tester", "auth_type": "session_token",
                 "agent_type": "vod", "user_id": 0, "session_key": "s1",
                 "repo_key": f"github:{OWNER}/{REPO}"}



def test_dir_without_trailing_slash_with_ref_returns_entries(upstream, _client):
    r = _client.get(f"{BASE}/contents/src?ref=feat%2Fissue-3311")
    assert r.status_code == 200
    assert r.json() == DIR_ENTRIES
    assert len(upstream.contents_urls()) == 2


def test_dir_with_trailing_slash_with_ref_single_request(upstream, _client):
    r = _client.get(f"{BASE}/contents/src/?ref=main")
    assert r.status_code == 200
    assert r.json() == DIR_ENTRIES
    assert len(upstream.calls) <= 2


def test_file_path_semantics_unchanged(upstream, _client):
    r = _client.get(f"{BASE}/contents/README.md?ref=main")
    assert r.status_code == 200
    assert r.json() == FILE_OBJECT
    assert len(upstream.calls) <= 2


def test_no_ref_existing_behavior_unchanged(upstream, _client):
    r = _client.get(f"{BASE}/contents/src")
    assert r.status_code == 200
    assert r.json() == DIR_ENTRIES
    assert len(upstream.calls) <= 2


def test_root_listing_unchanged(upstream, _client):
    r = _client.get(f"{BASE}/contents?ref=main")
    assert r.status_code == 200
    assert r.json() == ROOT_ENTRIES
    assert len(upstream.calls) <= 2


def test_dir_with_trailing_slash_without_ref_unchanged(upstream, _client):
    r = _client.get(f"{BASE}/contents/src/")
    assert r.status_code == 200
    assert r.json() == DIR_ENTRIES
    assert len(upstream.calls) <= 2


def test_nonexistent_dir_without_ref_returns_explicit_404(upstream, _client):
    r = _client.get(f"{BASE}/contents/no-such")
    assert r.status_code == 404
    detail = r.json()["detail"]
    assert detail.get("error_code") == "path_not_in_ref"
    assert detail["path"] == "no-such"
    assert any("/branches" in u for u in upstream.urls())



def test_nonexistent_dir_with_ref_returns_explicit_404(upstream, _client):
    r = _client.get(f"{BASE}/contents/no-such?ref=feat%2Fx")
    assert r.status_code == 404
    detail = r.json()["detail"]
    assert detail.get("error_code") == "path_not_in_ref"
    assert detail["path"] == "no-such"
    assert detail["ref"] == "feat/x"
    assert "no-such" in detail["message"]
    assert len(upstream.contents_urls()) == 2
    assert any("/commits" in u for u in upstream.urls())
    assert any("/git/trees/tree-root" in u for u in upstream.urls())


def test_existing_but_empty_listing_returns_note(upstream, _client):
    r = _client.get(f"{BASE}/contents/hollow?ref=main")
    assert r.status_code == 200
    assert r.json() == []
    note = r.headers.get(NOTE_HEADER, "")
    assert "empty" in note.lower()
    assert "hollow" in note


def test_existence_probe_unavailable_keeps_empty_result(upstream, _client):
    upstream.probe_status = 500
    r = _client.get(f"{BASE}/contents/hollow?ref=main")
    assert r.status_code == 200
    assert r.json() == []
    assert NOTE_HEADER in r.headers


def test_path_traversing_a_file_returns_404(upstream, _client):
    r = _client.get(f"{BASE}/contents/README.md/sub?ref=main")
    assert r.status_code == 404
    assert r.json()["detail"].get("error_code") in ("path_not_in_ref", "type_mismatch")



def test_github_provider_dir_normalization(upstream, github_upstream, _client):
    _use_github_provider()
    r = _client.get(f"{BASE}/contents/src?ref=main")
    assert r.status_code == 200
    assert r.json() == DIR_ENTRIES
    assert upstream.calls == []
    assert all(u.startswith("https://api.github.com/") for u in github_upstream.urls())


def test_github_provider_nonexistent_path_probe_uses_tree(github_upstream, _client):
    _use_github_provider()
    r = _client.get(f"{BASE}/contents/no-such?ref=main")
    assert r.status_code == 404
    assert r.json()["detail"].get("error_code") in ("path_not_in_ref", "type_mismatch")
    urls = github_upstream.urls()
    assert any("/commits/main" in u for u in urls)
    assert any("/git/trees/gh-tree-root" in u for u in urls)



def test_contents_contract_documents_path_convention():
    from src.api.openapi import custom_openapi
    schema = custom_openapi(app)
    op = schema["paths"]["/api/git-repo/{owner}/{repo}/contents/{path}"]["get"]
    text = json.dumps(op, ensure_ascii=False)
    assert "gitrepo_contents" == op["operationId"]
    assert "trailing slash" in text.lower() or "结尾斜杠" in text
    assert "path_not_in_ref" in text
