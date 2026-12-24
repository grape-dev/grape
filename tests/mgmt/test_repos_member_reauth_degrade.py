from __future__ import annotations

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from src.api.deps import require_org_member
from src.api.main import app
from src.domains.mgmt.routes import repos as repos_route


@pytest.fixture()
def client(monkeypatch):
    from src.domains.mgmt.auth import grape_account_db as gad
    from src.domains.mgmt.user import db as user_db

    user = {"id": "u-reauth-1", "username": "u-reauth", "auth_type": "jwt", "org_id": 0}
    app.dependency_overrides[require_org_member] = lambda: user

    monkeypatch.setattr(repos_route, "_repo_listable_providers", lambda: ["gitcode"])
    monkeypatch.setattr(repos_route, "is_platform_visible", lambda p: True, raising=False)
    monkeypatch.setattr(gad, "list_platform_links",
                        lambda uid: [{"provider": "gitcode", "source": "pat",
                                      "has_pat_token": True, "external_login": "u"}])
    monkeypatch.setattr(gad, "get_user_identities", lambda uid: [])
    monkeypatch.setattr(user_db, "get_user_repos", lambda uid: [])
    monkeypatch.setattr(user_db, "get_user_repos_synced_at", lambda uid: None)

    def _boom(*a, **kw):
        raise HTTPException(status_code=401, detail={
            "code": 401, "message": "gitcode token rejected", "action": "reauth_required"})

    monkeypatch.setattr(repos_route, "with_oauth_token", _boom)
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


def test_member_degrades_to_guide_when_all_pat_dead(client):
    r = client.get("/api/repos/member")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body.get("_no_vcs_binding") is True, body
    assert body.get("_reauth_provider") == "gitcode", body
    assert "PAT" in body.get("hint", ""), body
    assert "重新登录" not in body.get("hint", ""), body


def test_member_explicit_provider_still_401(client):
    r = client.get("/api/repos/member?provider=gitcode")
    assert r.status_code == 401, r.text
    detail = r.json().get("detail") or {}
    assert detail.get("provider") == "gitcode"
    assert detail.get("action") == "credential_invalid"
