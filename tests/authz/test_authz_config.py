"""BFF 配置面路由 · 本地 auth 读/写 + 失败语义。"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPE_AUTHZ_DB", str(tmp_path / "authz.sqlite"))
    from src.domains.authz import db, service

    db.reset()
    db.init()
    service.seed_min()
    from src.api import authz_config
    from src.api.deps import get_current_user_or_api_key

    app = FastAPI()
    app.include_router(authz_config.router)
    app.dependency_overrides[get_current_user_or_api_key] = lambda: {
        "id": 9, "auth_type": "jwt", "username": "tester",
    }
    with TestClient(app) as c:
        yield c
    db.reset()


def test_bff_config_routes_end_to_end(client):
    from src.api import authz_local

    authz_local.upsert_subject("grape:9")
    authz_local.grant(subject="grape:9", bundle="org-owner", scope="org:acme")
    authz_local.grant(subject="grape:9", bundle="repo-admin", scope="org:acme/repo:A")

    roles = client.get("/api/authz/roles", params={"org_id": "acme"})
    assert roles.status_code == 200
    admin = next(x for x in roles.json()["items"] if x["code"] == "repo-admin")
    assert admin["name_zh"] == "仓库管理员（全部）"

    caps = client.get("/api/authz/capabilities", params={"domain": "repo"})
    push = next(x for x in caps.json()["items"] if x["code"] == "repo.code.push")
    assert push["name_zh"] == "推送代码"

    bindings = client.get("/api/authz/bindings", params={"subject_ref": "grape:9"})
    assert any(x["bundle_code"] == "repo-admin" for x in bindings.json()["items"])

    put = client.put("/api/authz/org-default", json={"org_id": "acme", "mode": "none"})
    assert put.status_code == 200
    got = client.get("/api/authz/org-default", params={"org_id": "acme"})
    assert got.json()["mode"] == "none"

    bad = client.put("/api/authz/org-default", json={"org_id": "acme", "mode": "bogus"})
    assert bad.status_code == 400


def test_bff_unavailable_maps_503(client, monkeypatch):
    from src.api import authz_local
    from src.api.authz_pep import AuthzUnavailable

    def down(*args, **kwargs):
        raise AuthzUnavailable("db unavailable")

    monkeypatch.setattr(authz_local, "list_capabilities", down)
    res = client.get("/api/authz/capabilities")
    assert res.status_code == 503
    assert res.json()["error_code"] == "AUTHZ_UNAVAILABLE"