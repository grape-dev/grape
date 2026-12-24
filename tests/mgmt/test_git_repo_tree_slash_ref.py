import uuid
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from src.api.main import app
from src.api.deps import get_current_user_or_api_key
from src.domains.mgmt.user.repo_manager import UpstreamAPIError

UID = 98702
OWNER = "o"
REPO = "hello"
BOT = "bot_tok_456"
FULL_SHA = "a" * 40


@pytest.fixture(autouse=True)
def _client(monkeypatch):
    app.dependency_overrides[get_current_user_or_api_key] = \
        lambda: {"id": UID, "username": "git_tester", "auth_type": "session_token",
                 "agent_type": "vod", "user_id": 0, "session_key": "s1",
                 "repo_key": f"gitcode:{OWNER}/{REPO}"}
    yield TestClient(app)
    app.dependency_overrides.clear()


@pytest.fixture(autouse=True)
def _token(monkeypatch):
    monkeypatch.setattr("src.domains.mgmt.user.db.get_gitcode_token", lambda *a, **k: BOT)
    monkeypatch.setattr("src.domains.mgmt.user.db.get_github_token", lambda *a, **k: BOT)


def _override_user(repo_key: str):
    app.dependency_overrides[get_current_user_or_api_key] = lambda: {
        "id": UID, "username": "git_tester", "auth_type": "session_token",
        "agent_type": "vod", "user_id": 0, "session_key": "s1",
        "repo_key": repo_key}


def _routed_req_mock(recorded, route):
    def _fake_req(method, url, token="", body=None):
        recorded.append({"method": method, "url": url, "token": token, "body": body})
        for key, resp in route.items():
            if key in url:
                return resp
        return {"ok": True, "echo": {"method": method, "url": url, "body": body}}
    return _fake_req


def _commit_with_tree(sha, tree_sha):
    return {"sha": sha, "commit": {"tree": {"sha": tree_sha}, "message": "m"}}


class TestGitCodeTreeSlashRef:
    def test_slash_ref_resolves_tree_sha_first(self, monkeypatch):
        recorded = []
        tree_sha = "abc123def456"
        monkeypatch.setattr(
            "src.domains.mgmt.user.repo_manager._req",
            _routed_req_mock(recorded, {
                "/commits": _commit_with_tree("c111222333", tree_sha),
            }))
        r = TestClient(app).get(f"/api/git-repo/{OWNER}/{REPO}/tree?ref=feat/issue-11")
        assert r.status_code == 200
        commits = [c for c in recorded if "/commits" in c["url"] and "sha=feat" in c["url"]]
        assert commits, "含斜杠 ref 必须先经 commits 解析（query 形态）"
        assert "sha=feat%2Fissue-11" in commits[-1]["url"], "ref 必须 urlencode，不裸插路径段"
        trees = [c for c in recorded if "/git/trees/" in c["url"]]
        assert trees and trees[-1]["url"].endswith(f"/git/trees/{tree_sha}"), \
            "取树必须用解析出的无斜杠 sha"

    def test_non_slash_ref_validated_then_resolved(self, monkeypatch):
        recorded = []
        tree_sha = "abc123def456"
        monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req",
            _routed_req_mock(recorded, {
                "/commits": _commit_with_tree("c111222333", tree_sha),
            }))
        r = TestClient(app).get(f"/api/git-repo/{OWNER}/{REPO}/tree?ref=main")
        assert r.status_code == 200
        commits = [c for c in recorded if "/commits" in c["url"] and "sha=main" in c["url"]]
        assert commits, "非斜杠 ref 必须先经 commits 存在性校验"
        trees = [c for c in recorded if "/git/trees/" in c["url"]]
        assert trees and trees[-1]["url"].endswith(f"/git/trees/{tree_sha}"), \
            "取树必须用解析出的 tree sha"

    def test_full_sha_ref_direct_no_validation(self, monkeypatch):
        recorded = []
        monkeypatch.setattr(
            "src.domains.mgmt.user.repo_manager._req",
            _routed_req_mock(recorded, {}))
        r = TestClient(app).get(f"/api/git-repo/{OWNER}/{REPO}/tree?ref={FULL_SHA}")
        assert r.status_code == 200
        assert recorded[-1]["url"].endswith(f"/git/trees/{FULL_SHA}")
        assert not any("/commits" in c["url"] for c in recorded), "sha ref 不得多一次请求"

    def test_empty_ref_resolves_default(self, monkeypatch):
        recorded = []
        tree_sha = "abc123def456"
        monkeypatch.setattr(
            "src.domains.mgmt.user.repo_manager._req",
            _routed_req_mock(recorded, {
                "/branches": [{"name": "main"}],
                "/commits": _commit_with_tree("c111222333", tree_sha),
            }))
        r = TestClient(app).get(f"/api/git-repo/{OWNER}/{REPO}/tree")
        assert r.status_code == 200
        assert recorded[-1]["url"].endswith(f"/git/trees/{tree_sha}")

    def test_nonexistent_ref_returns_404_empty_commits(self, monkeypatch):
        recorded = []
        monkeypatch.setattr(
            "src.domains.mgmt.user.repo_manager._req",
            _routed_req_mock(recorded, {
                "/commits": [],
            }))
        r = TestClient(app).get(f"/api/git-repo/{OWNER}/{REPO}/tree?ref=nosuchref")
        assert r.status_code == 404
        envelope = r.json()["detail"]
        assert envelope["code"] == 404
        assert "nosuchref" in envelope["message"]
        assert not any("/git/trees/" in c["url"] for c in recorded), \
            "不存在 ref 不得再透传 git/trees（上游会返回 200 空树）"

    def test_nonexistent_slash_ref_returns_404(self, monkeypatch):
        monkeypatch.setattr(
            "src.domains.mgmt.user.repo_manager._req",
            _routed_req_mock([], {
                "/commits": [],
            }))
        r = TestClient(app).get(f"/api/git-repo/{OWNER}/{REPO}/tree?ref=feat/nosuch-branch")
        assert r.status_code == 404
        assert r.json()["detail"]["code"] == 404

    def test_nonexistent_ref_upstream_404_passthrough(self, monkeypatch):
        def _fake_req(method, url, token="", body=None):
            raise UpstreamAPIError(method, url, 404, "Not Found")
        monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req", _fake_req)
        r = TestClient(app).get(f"/api/git-repo/{OWNER}/{REPO}/tree?ref=nosuchref")
        assert r.status_code == 404
        assert r.json()["detail"]["code"] == 404
        assert "Not Found" in r.json()["detail"]["message"]

    def test_commits_parse_failure_returns_404(self, monkeypatch):
        monkeypatch.setattr(
            "src.domains.mgmt.user.repo_manager._req",
            _routed_req_mock([], {
                "/commits": {"unexpected": True},
            }))
        r = TestClient(app).get(f"/api/git-repo/{OWNER}/{REPO}/tree?ref=feat/issue-11")
        assert r.status_code == 404
        assert r.json()["detail"]["code"] == 404

    def test_recursive_gitcode_rejected(self, monkeypatch):
        monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req", _routed_req_mock([], {}))
        r = TestClient(app).get(f"/api/git-repo/{OWNER}/{REPO}/tree?ref=feat/issue-11&depth=recursive")
        assert r.status_code == 400
        assert "暂不支持递归" in r.json()["detail"]["message"]


class TestGitHubTreeSlashRef:
    def test_github_slash_ref_uses_commit_tree_sha(self, monkeypatch):
        _override_user(f"github:{OWNER}/{REPO}")
        recorded = []
        tree_sha = "gh_tree_9a8b7c"
        monkeypatch.setattr(
            "src.domains.mgmt.user.repo_manager._github_req",
            _routed_req_mock(recorded, {
                "/commits/": _commit_with_tree("ghc111", tree_sha),
            }))
        r = TestClient(app).get(f"/api/git-repo/{OWNER}/{REPO}/tree?ref=feat/issue-11")
        assert r.status_code == 200
        commits = [c for c in recorded if "/commits/" in c["url"]]
        assert commits, "GitHub 含斜杠 ref 走 commits 解析"
        assert recorded[-1]["url"].endswith(f"/git/trees/{tree_sha}")

    def test_github_non_slash_ref_keeps_behavior(self, monkeypatch):
        _override_user(f"github:{OWNER}/{REPO}")
        recorded = []
        monkeypatch.setattr(
            "src.domains.mgmt.user.repo_manager._github_req",
            _routed_req_mock(recorded, {
                "/commits/": _commit_with_tree("ghc222", "gh_tree_5566"),
            }))
        r = TestClient(app).get(f"/api/git-repo/{OWNER}/{REPO}/tree?ref=main")
        assert r.status_code == 200
        assert recorded[-1]["url"].endswith("/git/trees/main"), \
            "无斜杠 ref 保持直连，不触发解析"

    def test_github_recursive_slash_ref_resolves(self, monkeypatch):
        _override_user(f"github:{OWNER}/{REPO}")
        recorded = []
        tree_sha = "gh_tree_recur"
        monkeypatch.setattr(
            "src.domains.mgmt.user.repo_manager._github_req",
            _routed_req_mock(recorded, {
                "/commits/": _commit_with_tree("ghc333", tree_sha),
            }))
        r = TestClient(app).get(f"/api/git-repo/{OWNER}/{REPO}/tree?ref=feat/issue-11&depth=recursive")
        assert r.status_code == 200
        assert f"git/trees/{tree_sha}?" in recorded[-1]["url"] or \
            recorded[-1]["url"].endswith(f"git/trees/{tree_sha}")
        assert "recursive" in recorded[-1]["url"]
