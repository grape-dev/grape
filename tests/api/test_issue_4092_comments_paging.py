import importlib
import urllib.parse

import pytest
from fastapi.testclient import TestClient

from src.api.deps import get_current_user_or_api_key
from src.api.main import app

gra = importlib.import_module("src.api.git_repo_api")

OWNER, REPO, NUMBER = "grape-dev", "grape", "4092"
BASE = f"/api/git-repo/{OWNER}/{REPO}/issues/{NUMBER}/comments"


def _comments(total: int) -> list[dict]:
    return [{"id": 1000 + i, "body": f"c{i}", "user": {"username": "u"},
             "created_at": f"2026-11-24T00:00:{i:02d}+08:00"} for i in range(1, total + 1)]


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


def _patch_upstream(monkeypatch, total: int = 25):
    store = _comments(total)
    calls: list[str] = []

    def fake_req(provider, method, url, token, payload=None):
        calls.append(url)
        q = _query(url)
        page = int(q.get("page", 1))
        per_page = int(q.get("per_page", 20))
        return store[(page - 1) * per_page: page * per_page]

    monkeypatch.setattr(gra, "_vcs_req", fake_req)
    return calls


class TestCommentsListPaging4092:
    def test_default_envelope_reports_total_and_has_more(self, monkeypatch, client):
        _patch_upstream(monkeypatch, total=25)
        r = client.get(BASE)
        assert r.status_code == 200
        out = r.json()
        assert isinstance(out, dict)
        assert set(out) >= {"comments", "total", "page", "per_page", "has_more"}
        assert out["total"] == 25
        assert out["page"] == 1 and out["per_page"] == 20
        assert len(out["comments"]) == 20
        assert out["has_more"] is True

    def test_page_turn_no_overlap_no_gap(self, monkeypatch, client):
        _patch_upstream(monkeypatch, total=25)
        d1 = client.get(f"{BASE}?page=1&per_page=20").json()
        d2 = client.get(f"{BASE}?page=2&per_page=20").json()
        ids1 = [c["id"] for c in d1["comments"]]
        ids2 = [c["id"] for c in d2["comments"]]
        assert len(ids1) == 20 and len(ids2) == 5
        assert not set(ids1) & set(ids2)
        assert ids1 + ids2 == [c["id"] for c in _comments(25)]
        assert d2["total"] == 25
        assert d2["has_more"] is False

    def test_page_beyond_last_is_empty_not_error(self, monkeypatch, client):
        _patch_upstream(monkeypatch, total=25)
        out = client.get(f"{BASE}?page=4&per_page=20").json()
        assert out["comments"] == []
        assert out["has_more"] is False
        assert out["total"] == 25

    def test_per_page_zero_returns_full_list(self, monkeypatch, client):
        _patch_upstream(monkeypatch, total=25)
        out = client.get(f"{BASE}?per_page=0").json()
        assert len(out["comments"]) == 25
        assert out["per_page"] == 0 and out["has_more"] is False

    def test_per_page_over_100_clamped(self, monkeypatch, client):
        _patch_upstream(monkeypatch, total=25)
        out = client.get(f"{BASE}?per_page=101").json()
        assert out["per_page"] == 100
        assert len(out["comments"]) == 25

    def test_shape_array_keeps_legacy_top_level_array(self, monkeypatch, client):
        _patch_upstream(monkeypatch, total=25)
        out = client.get(f"{BASE}?shape=array").json()
        assert isinstance(out, list)
        assert len(out) == 25

    def test_upstream_ignoring_page_param_does_not_loop(self, monkeypatch, client):
        store = _comments(25)
        calls: list[str] = []

        def fake_req(provider, method, url, token, payload=None):
            calls.append(url)
            return store[:20]

        monkeypatch.setattr(gra, "_vcs_req", fake_req)
        out = client.get(BASE).json()
        assert len(calls) <= 2
        assert out["total"] == 20
        assert out["has_more"] is False
        assert out["truncated"] is False

    def test_full_traversal_over_100_comments(self, monkeypatch, client):
        _patch_upstream(monkeypatch, total=250)
        collected: list[int] = []
        page = 1
        while True:
            out = client.get(f"{BASE}?page={page}&per_page=100").json()
            assert out["total"] == 250
            assert out["truncated"] is False
            collected += [c["id"] for c in out["comments"]]
            if not out["has_more"]:
                break
            page += 1
        assert page == 3
        assert collected == [c["id"] for c in _comments(250)]
        assert len(set(collected)) == len(collected)

    def test_page_cap_sets_truncated_flag(self, monkeypatch, client):
        _patch_upstream(monkeypatch, total=2500)
        out = client.get(f"{BASE}?per_page=0").json()
        assert out["truncated"] is True
        assert out["total"] == 2000
        assert out["has_more"] is False

    def test_non_array_upstream_reports_502_instead_of_empty(self, monkeypatch, client):

        def fake_req(provider, method, url, token, payload=None):
            return {"message": "internal upstream error", "code": 500}

        monkeypatch.setattr(gra, "_vcs_req", fake_req)
        r = client.get(BASE)
        assert r.status_code == 502
        assert "非数组" in str(r.json()["detail"])
