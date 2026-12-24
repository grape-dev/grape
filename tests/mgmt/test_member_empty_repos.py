import os
import sys

import pytest
from fastapi.testclient import TestClient

SRC = os.path.join(os.path.dirname(__file__), "..", "..", "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)

UID = 1
USER = {"id": UID, "username": "u_empty", "auth_type": "jwt", "org_id": 0}

_saved_repos = {}


@pytest.fixture()
def client():
    from src.api.main import app
    from src.api.deps import get_current_user, get_current_user_or_api_key
    from src.domains.mgmt.user import db as user_db
    from src.domains.mgmt.auth import grape_account_db as acct_db

    def _fake_identities(uid):
        return [{"provider": "gitcode"}]

    def _fake_platform_links(uid):
        return [{"provider": "gitcode", "source": "identity", "status": 1,
                 "token_usable": True, "has_pat_token": False,
                 "has_oauth_token": True, "external_login": "u_empty"}]

    def _fake_get_user_repos(uid):
        return []

    def _fake_get_synced_at(uid):
        return None

    def _fake_save(uid, repos, providers=None, **kwargs):
        _saved_repos["repos"] = list(repos)
        _saved_repos["providers"] = list(providers or [])
        return True

    orig = (user_db.get_user_repos, user_db.get_user_repos_synced_at, user_db.save_user_repos)
    user_db.get_user_repos = _fake_get_user_repos
    user_db.get_user_repos_synced_at = _fake_get_synced_at
    user_db.save_user_repos = _fake_save

    orig_acct = acct_db.get_user_identities
    acct_db.get_user_identities = _fake_identities
    orig_links = acct_db.list_platform_links
    acct_db.list_platform_links = _fake_platform_links

    app.dependency_overrides[get_current_user] = lambda: USER
    app.dependency_overrides[get_current_user_or_api_key] = lambda: USER
    yield TestClient(app)
    app.dependency_overrides.clear()
    acct_db.get_user_identities = orig_acct
    acct_db.list_platform_links = orig_links
    user_db.get_user_repos, user_db.get_user_repos_synced_at, user_db.save_user_repos = orig
    _saved_repos.clear()


def test_member_empty_repos_returns_200(client, monkeypatch):
    from src.domains.mgmt.routes import repos as repos_route

    monkeypatch.setattr(repos_route, "with_oauth_token",
                        lambda user, provider, fn, *a, **kw: [])

    r = client.get("/api/repos/member")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["repos"] == []
    assert body.get("_cached") is False

    saved = _saved_repos.get("repos")
    assert saved is not None, "合法空结果未落库（每次请求都会穿透缓存直连 VCS）"
    assert saved == []


def test_sync_empty_repos_returns_200(client, monkeypatch):
    from src.domains.mgmt.routes import repos as repos_route

    monkeypatch.setattr(repos_route, "with_oauth_token",
                        lambda user, provider, fn, *a, **kw: [])

    r = client.post("/api/repos/sync")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["repos"] == []
    assert body.get("message") == "同步成功"

    saved = _saved_repos.get("repos")
    assert saved is not None, "合法空结果未落库"
    assert saved == []


def test_member_fetch_failure_still_502(client, monkeypatch):
    from src.domains.mgmt.routes import repos as repos_route

    def _boom(user, provider, fn, *a, **kw):
        raise RuntimeError("network down")

    monkeypatch.setattr(repos_route, "with_oauth_token", _boom)

    r = client.get("/api/repos/member")
    assert r.status_code == 502, r.text


def test_sync_fetch_failure_still_502(client, monkeypatch):
    from src.domains.mgmt.routes import repos as repos_route

    def _boom(user, provider, fn, *a, **kw):
        raise RuntimeError("network down")

    monkeypatch.setattr(repos_route, "with_oauth_token", _boom)

    r = client.post("/api/repos/sync")
    assert r.status_code == 502, r.text
