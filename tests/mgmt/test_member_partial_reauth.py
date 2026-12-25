import os
import sys

import pytest
from fastapi.testclient import TestClient

SRC = os.path.join(os.path.dirname(__file__), "..", "..", "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)

UID = 1
USER = {"id": UID, "username": "u_partial", "auth_type": "jwt", "org_id": 0}

CACHED = [
    {"repo_key": "gitcode:me/old1", "full_name": "me/old1"},
    {"repo_key": "gitcode:me/old2", "full_name": "me/old2"},
    {"repo_key": "github:me/gh1", "full_name": "me/gh1"},
]
GITCODE_LIVE = [
    {"repo_key": "gitcode:me/old1", "full_name": "me/old1"},
    {"repo_key": "gitcode:me/old2", "full_name": "me/old2"},
    {"repo_key": "gitcode:me/new1", "full_name": "me/new1"},
]

_saved_repos = {}


@pytest.fixture(scope="module")
def client():
    from src.api.main import app
    from src.api.deps import get_current_user, get_current_user_or_api_key
    from src.domains.mgmt.routes import repos as repos_route
    from src.domains.mgmt.user import db as user_db

    from src.domains.mgmt.auth import grape_account_db as acct_db

    def _fake_links(uid):
        return [{"provider": "gitcode", "token_usable": True},
                {"provider": "github", "token_usable": True}]

    def _fake_get_user_repos(uid):
        return list(CACHED)

    def _fake_get_synced_at(uid):
        return None

    def _fake_save(uid, repos, providers=None, **kwargs):
        _saved_repos["repos"] = list(repos)
        _saved_repos["providers"] = list(providers) if providers is not None else None
        return True

    orig_get = user_db.get_user_repos
    orig_synced = user_db.get_user_repos_synced_at
    orig_save = user_db.save_user_repos

    user_db.get_user_repos = _fake_get_user_repos
    user_db.get_user_repos_synced_at = _fake_get_synced_at
    user_db.save_user_repos = _fake_save

    orig_linked = acct_db.list_platform_links
    acct_db.list_platform_links = _fake_links

    orig_probe = repos_route._start_stale_probe_async
    repos_route._start_stale_probe_async = lambda *a, **kw: None
    with repos_route._REFRESH_GUARD:
        repos_route._REFRESH_INFLIGHT.clear()

    app.dependency_overrides[get_current_user] = lambda: USER
    app.dependency_overrides[get_current_user_or_api_key] = lambda: USER
    yield TestClient(app)
    app.dependency_overrides.clear()
    acct_db.list_platform_links = orig_linked
    repos_route._start_stale_probe_async = orig_probe
    user_db.get_user_repos = orig_get
    user_db.get_user_repos_synced_at = orig_synced
    user_db.save_user_repos = orig_save
    with repos_route._REFRESH_GUARD:
        repos_route._REFRESH_INFLIGHT.clear()
    _saved_repos.clear()


def test_member_partial_reauth_saves_cache(client, monkeypatch):
    from src.domains.mgmt.routes import repos as repos_route
    from src.api.oauth_token import with_oauth_token
    from fastapi import HTTPException

    def _fake_with_oauth_token(user, provider, fn, *a, **kw):
        if provider == "gitcode":
            return list(GITCODE_LIVE)
        raise HTTPException(status_code=401, detail={"code": 401,
            "message": "github token expired", "action": "reauth_required"})

    monkeypatch.setattr(repos_route, "with_oauth_token", _fake_with_oauth_token)

    r = client.get("/api/repos/member")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body.get("_cached") is True
    assert body.get("_stale") is True
    assert {x["repo_key"] for x in body["repos"]} == {
        "gitcode:me/old1", "gitcode:me/old2", "github:me/gh1"}

    key = repos_route._member_refresh_key(UID, ["gitcode", "github"])
    assert repos_route._wait_member_refresh(key, 5), "后台刷新未完成"

    saved = _saved_repos.get("repos")
    assert saved is not None, "partial 分支未调用 save_user_repos（旧bug复现）"
    saved_keys = {x["repo_key"] for x in saved}
    assert "gitcode:me/new1" in saved_keys, "新仓库未落库 → check_repo_access 会 403"
    assert "github:me/gh1" in saved_keys, "失败平台旧缓存被覆盖丢失"
    assert len(saved) == 4, saved_keys
    assert _saved_repos.get("providers") == ["gitcode"], "只替换成功平台"
