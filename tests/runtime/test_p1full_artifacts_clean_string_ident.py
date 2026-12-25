import importlib
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

gra = importlib.import_module("src.api.git_repo_api")


def _client(monkeypatch):
    from fastapi.testclient import TestClient

    from src.api.deps import get_current_user_or_api_key
    from src.api.main import app

    def _fake_req(provider, method, url, token, body=None):
        if method == "GET":
            return []
        return {}

    monkeypatch.setattr(gra, "_vcs_req", _fake_req)
    monkeypatch.setattr(gra, "_repo_token", lambda *a, **k: "tok")
    app.dependency_overrides[get_current_user_or_api_key] = lambda: {
        "id": 1, "username": "u", "auth_type": "session_token",
        "agent_type": "vod", "user_id": 0, "repo_key": "gitee:o/livefire"}
    yield TestClient(app)
    app.dependency_overrides.clear()


def test_artifacts_clean_accepts_gitee_string_ident(monkeypatch):
    for client in _client(monkeypatch):
        r = client.post("/api/git-repo/o/livefire/issues/IKUZJW/artifacts/clean")
        assert r.status_code == 200, r.text
        assert r.json()["dry_run"] is True


def test_artifacts_clean_accepts_numeric_ident(monkeypatch):
    for client in _client(monkeypatch):
        r = client.post("/api/git-repo/o/hello/issues/39/artifacts/clean")
        assert r.status_code == 200, r.text
        assert r.json()["dry_run"] is True
