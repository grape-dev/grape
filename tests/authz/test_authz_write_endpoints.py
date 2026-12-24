# -*- coding: utf-8 -*-
"""authz 配置面写端点行为测试：副作用、权限与 dry_run 语义。"""

from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

ORG = "acme"


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPE_AUTHZ_DB", str(tmp_path / "authz.sqlite"))
    monkeypatch.delenv("GRAPE_AUTHZ_MODE", raising=False)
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


def _seed_owner():
    from src.api import authz_local

    authz_local.upsert_subject("grape:9")
    authz_local.grant(subject="grape:9", bundle="org-owner", scope=f"org:{ORG}")
    authz_local.grant(subject="grape:9", bundle="repo-admin", scope=f"org:{ORG}")


def _active_bindings(subject_ref: str):
    from src.api import authz_local

    return [b for b in authz_local.list_bindings(subject_ref=subject_ref)
            if b.get("status") == "active"]


def test_subject_upsert_creates_subject_and_requires_grant(client):
    from src.domains.authz import service

    res = client.post("/api/authz/subjects/upsert", json={
        "external_ref": "key:42", "kind": "service", "org_id": ORG,
    })
    assert res.status_code == 403

    _seed_owner()
    res = client.post("/api/authz/subjects/upsert", json={
        "external_ref": "key:42", "kind": "service", "org_id": ORG,
    })
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "active" and body["id"]
    sub = service.get_subject("key:42")
    assert sub and sub["kind"] == "service" and sub["status"] == "active"


def test_api_key_grants_grants_and_revokes_with_side_effect(client, monkeypatch):
    from src.api import authz_local, db_setup

    class _TokenDb:
        def execute(self, sql, params):
            assert "api_tokens" in sql
            owner = "9" if str(params[0]) == "77" else "10"
            return SimpleNamespace(fetchone=lambda: (owner,))

    monkeypatch.setattr(db_setup, "db", _TokenDb())
    monkeypatch.setattr(db_setup, "db_lock", threading.RLock())
    _seed_owner()

    res = client.put("/api/authz/api-keys/77/grants", json={
        "org_id": ORG, "scope": f"org:{ORG}", "capabilities": ["repo.code.read"],
    })
    assert res.status_code == 200, res.text
    assert res.json()["revoked"] is False
    assert res.json()["granted"]["id"]
    assert res.json()["capabilities"] == ["repo.code.read"]
    active = _active_bindings("key:77")
    assert len(active) == 1
    assert active[0]["bundle_code"].startswith("key-77-")
    eff = authz_local.get_effective(subject="key:77", capability="repo.code.read",
                                    scope=f"org:{ORG}")
    assert eff["allow"] is True

    revoke = client.put("/api/authz/api-keys/77/grants", json={
        "org_id": ORG, "scope": f"org:{ORG}", "capabilities": [],
    })
    assert revoke.status_code == 200, revoke.text
    assert revoke.json()["revoked"] is True
    assert _active_bindings("key:77") == []
    eff = authz_local.get_effective(subject="key:77", capability="repo.code.read",
                                    scope=f"org:{ORG}")
    assert eff["allow"] is False


def test_api_key_grants_rejects_not_owned_key(client, monkeypatch):
    from src.api import db_setup

    class _TokenDb:
        def execute(self, sql, params):
            return SimpleNamespace(fetchone=lambda: ("10",))

    monkeypatch.setattr(db_setup, "db", _TokenDb())
    monkeypatch.setattr(db_setup, "db_lock", threading.RLock())
    _seed_owner()
    res = client.put("/api/authz/api-keys/77/grants", json={
        "org_id": ORG, "scope": f"org:{ORG}", "capabilities": ["repo.code.read"],
    })
    assert res.status_code == 403
    assert res.json()["detail"]["error_code"] == "API_KEY_NOT_OWNED"


def test_api_key_grants_rejects_capability_exceeds_owner(client, monkeypatch):
    from src.api import authz_local, db_setup

    class _TokenDb:
        def execute(self, sql, params):
            return SimpleNamespace(fetchone=lambda: ("9",))

    monkeypatch.setattr(db_setup, "db", _TokenDb())
    monkeypatch.setattr(db_setup, "db_lock", threading.RLock())
    authz_local.upsert_subject("grape:9")
    authz_local.grant(subject="grape:9", bundle="org-member", scope=f"org:{ORG}")

    res = client.put("/api/authz/api-keys/77/grants", json={
        "org_id": ORG, "scope": f"org:{ORG}", "capabilities": ["repo.code.push"],
    })
    assert res.status_code == 403
    detail = res.json()["detail"]
    assert detail["error_code"] == "CAPABILITY_EXCEEDS_OWNER"
    assert detail["capability"] == "repo.code.push"
    assert detail["scope"] == f"org:{ORG}"
    assert _active_bindings("key:77") == []


def test_role_delete_removes_custom_role(client):
    from src.api import authz_local
    from src.domains.authz import service

    _seed_owner()
    up = client.put("/api/authz/roles/team-reviewer", json={
        "code": "team-reviewer", "org_id": ORG, "capabilities": ["repo.code.read"],
    })
    assert up.status_code == 200, up.text
    assert service.get_bundle("team-reviewer", ORG)

    res = client.delete("/api/authz/roles/team-reviewer", params={"org_id": ORG})
    assert res.status_code == 200, res.text
    assert service.get_bundle("team-reviewer", ORG) is None
    codes = {r["code"] for r in authz_local.list_roles(ORG)}
    assert "team-reviewer" not in codes


def test_simulate_adds_bundle_without_writing_bindings(client):
    from src.api import authz_local

    _seed_owner()
    authz_local.upsert_subject("grape:10")
    before = _active_bindings("grape:10")
    res = client.post("/api/authz/simulate", json={
        "subject": "grape:10", "scope": f"org:{ORG}",
        "add_bundles": ["repo-viewer"], "remove_bundles": [],
    })
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["allow"] is True and body["dry_run"] is True
    assert "repo.code.read" in body["added"]
    assert body["changes"]["repo-viewer"]["action"] == "grant"
    assert _active_bindings("grape:10") == before


def test_simulate_role_reports_capability_delta_without_mutation(client):
    from src.api import authz_local

    _seed_owner()
    authz_local.upsert_subject("grape:10")
    authz_local.grant(subject="grape:10", bundle="repo-viewer", scope=f"org:{ORG}")
    res = client.post("/api/authz/simulate-role", json={
        "role_code": "repo-viewer", "org_id": ORG,
        "capabilities": ["repo.code.read", "repo.code.push"],
    })
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["dry_run"] is True
    assert body["affected_subjects"] >= 1
    assert "repo.code.push" in body["added"]
    current = {c["code"] for c in
               authz_local.role_capabilities("repo-viewer", ORG)["items"]}
    assert "repo.code.push" not in current


def test_simulate_key_reports_delta_against_existing_binding(client):
    from src.api import authz_local

    _seed_owner()
    authz_local.upsert_subject("key:77", "service")
    authz_local.grant(subject="key:77", bundle="repo-viewer", scope=f"org:{ORG}")
    res = client.post("/api/authz/simulate-key", json={
        "key_id": "77", "scope": f"org:{ORG}",
        "capabilities": ["repo.code.read", "repo.code.push"],
    })
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["allow"] is True and body["dry_run"] is True
    assert "repo.code.push" in body["added"]
    # 既有绑定仍在（只读模拟不写库）
    assert len(_active_bindings("key:77")) == 1