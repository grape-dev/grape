import importlib
import urllib.parse

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from src.api.deps import get_current_user_or_api_key
from src.api.main import app

gra = importlib.import_module("src.api.git_repo_api")

OWNER, REPO, NUMBER = "grape-dev", "grape", "4092"
BASE = f"/api/git-repo/{OWNER}/{REPO}/issues/{NUMBER}/comments"


def _comments(total: int) -> list[dict]:
    return [{"id": 1000 + i, "body": f"c{i}"} for i in range(1, total + 1)]


def _query(url: str) -> dict:
    q = urllib.parse.urlparse(url).query
    return {k: v[0] for k, v in urllib.parse.parse_qs(q).items()}


@pytest.fixture
def client(monkeypatch):
    app.dependency_overrides[get_current_user_or_api_key] = \
        lambda: {"id": "7", "username": "alice", "auth_type": "session_token",
                 "agent_type": "vod", "user_id": 0, "session_key": "s1",
                 "repo_key": f"gitcode:{OWNER}/{REPO}"}
    monkeypatch.setattr(gra, "_repo_token", lambda *a, **k: "tok")
    yield TestClient(app)
    app.dependency_overrides.clear()


class TestCommentGetById4092:
    def test_flat_endpoint_hit_returns_single_comment(self, monkeypatch, client):
        calls: list[str] = []
        target = {"id": 2002, "body": "target body", "user": {"username": "u"},
                  "issue_url": f"https://gitcode.com/{OWNER}/{REPO}/issues/{NUMBER}"}

        def fake_req(provider, method, url, token, payload=None):
            calls.append(url)
            if "/issues/comments/2002" in url:
                return target
            raise AssertionError(f"不应发生列表扫描: {url}")

        monkeypatch.setattr(gra, "_vcs_req", fake_req)
        r = client.get(f"{BASE}/2002")
        assert r.status_code == 200
        assert r.json() == target
        assert len(calls) == 1

    def test_flat_hit_on_other_issue_is_rejected(self, monkeypatch, client):
        store = _comments(30)

        def fake_req(provider, method, url, token, payload=None):
            if "/issues/comments/" in url:
                return {"id": 5000, "body": "other issue comment",
                        "issue_url": f"https://gitcode.com/{OWNER}/{REPO}/issues/9999"}
            q = _query(url)
            page, per_page = int(q.get("page", 1)), int(q.get("per_page", 20))
            return store[(page - 1) * per_page: page * per_page]

        monkeypatch.setattr(gra, "_vcs_req", fake_req)
        r = client.get(f"{BASE}/5000")
        assert r.status_code == 404
        assert "9999" in str(r.json()["detail"])

    def test_flat_hit_without_attribution_needs_issue_scan(self, monkeypatch, client):
        store = _comments(150)
        calls: list[str] = []

        def fake_req(provider, method, url, token, payload=None):
            calls.append(url)
            if "/issues/comments/1120" in url:
                return {"id": 1120, "body": "c120"}
            q = _query(url)
            page, per_page = int(q.get("page", 1)), int(q.get("per_page", 20))
            return store[(page - 1) * per_page: page * per_page]

        monkeypatch.setattr(gra, "_vcs_req", fake_req)
        r = client.get(f"{BASE}/1120")
        assert r.status_code == 200
        assert r.json()["id"] == 1120 and r.json()["body"] == "c120"
        assert len(calls) >= 2

    def test_falls_back_to_page_scan_when_flat_path_unsupported(self, monkeypatch, client):
        store = _comments(150)
        calls: list[str] = []

        def fake_req(provider, method, url, token, payload=None):
            calls.append(url)
            if "/issues/comments/" in url:
                raise HTTPException(status_code=404, detail={"code": 404, "message": "not found"})
            q = _query(url)
            page, per_page = int(q.get("page", 1)), int(q.get("per_page", 20))
            return store[(page - 1) * per_page: page * per_page]

        monkeypatch.setattr(gra, "_vcs_req", fake_req)
        r = client.get(f"{BASE}/1120")
        assert r.status_code == 200
        assert r.json()["id"] == 1120
        assert r.json()["body"] == "c120"

    def test_unknown_comment_id_is_404_with_locatable_message(self, monkeypatch, client):
        store = _comments(30)

        def fake_req(provider, method, url, token, payload=None):
            if "/issues/comments/" in url:
                raise HTTPException(status_code=404, detail={"code": 404, "message": "not found"})
            q = _query(url)
            page, per_page = int(q.get("page", 1)), int(q.get("per_page", 20))
            return store[(page - 1) * per_page: page * per_page]

        monkeypatch.setattr(gra, "_vcs_req", fake_req)
        r = client.get(f"{BASE}/999999")
        assert r.status_code == 404
        detail = r.json()["detail"]
        assert "999999" in str(detail)
        assert f"#{NUMBER}" in str(detail) or str(NUMBER) in str(detail)

    def test_permission_error_is_not_downgraded_to_404(self, monkeypatch, client):
        def fake_req(provider, method, url, token, payload=None):
            raise HTTPException(status_code=403, detail={"code": 403, "message": "forbidden"})

        monkeypatch.setattr(gra, "_vcs_req", fake_req)
        r = client.get(f"{BASE}/2002")
        assert r.status_code == 403


def test_comment_id_matches_outbound_ledger_content_id():
    from src.kernel.outbound_ledger import extract_content_id

    comment = {"id": 1120, "comment_id": "1120", "body": "c120"}
    ledger_id = extract_content_id({"id": 1120}, "issue_comment")
    assert ledger_id == "1120"
    assert ledger_id in gra._comment_id_candidates(comment)
