"""authz_revoke 审计记录真实操作者回归测试。"""

from __future__ import annotations

import hashlib
import threading
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

ORG = "acme"


class _Writer:
    def __init__(self):
        self.events = []

    def write(self, event):
        self.events.append(event)


@pytest.fixture()
def audit_env(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPE_AUTHZ_DB", str(tmp_path / "authz.sqlite"))
    monkeypatch.setenv("GRAPE_AUDIT_ENABLED", "1")
    monkeypatch.delenv("GRAPE_AUTHZ_MODE", raising=False)
    from src.domains.authz import db, service
    from src.domains.mgmt.audit import bridge

    db.reset()
    db.init()
    writer = _Writer()
    monkeypatch.setattr(bridge, "_STORE", writer)
    service.seed_min()
    writer.events.clear()
    yield service, writer
    db.reset()


@pytest.fixture()
def api_client(audit_env):
    from src.api import authz_config, authz_local
    from src.api.deps import get_current_user_or_api_key

    _, writer = audit_env
    authz_local.upsert_subject("grape:9")
    authz_local.grant(subject="grape:9", bundle="org-owner", scope=f"org:{ORG}", granted_by="system")
    authz_local.upsert_subject("grape:2")
    authz_local.grant(subject="grape:2", bundle="org-member", scope=f"org:{ORG}", granted_by="system")
    writer.events.clear()

    app = FastAPI()
    app.include_router(authz_config.router)
    app.dependency_overrides[get_current_user_or_api_key] = lambda: {
        "id": 9, "auth_type": "jwt", "username": "tester",
    }
    with TestClient(app) as client:
        yield client, writer


def test_jwt_revoke_records_real_operator(api_client):
    client, writer = api_client
    res = client.post("/api/authz/bindings", json={
        "op": "revoke", "subject": "grape:2", "bundle": "org-member",
        "scope": f"org:{ORG}", "org_id": ORG,
    })
    assert res.status_code == 200, res.text
    assert res.json()["revoked"] == 1

    events = [e for e in writer.events if e.event_type == "authz_revoke"]
    assert len(events) == 1
    event = events[0]
    row = event.to_row()
    assert event.actor.id == "9"
    assert event.actor.type == "user"
    assert row["actor_id"] == "9"
    assert row["actor_type"] == "user"
    assert row["operator_id"] == "9"
    assert row["user_id"] == "9"
    assert event.detail == {
        "subject": "grape:2", "bundle": "org-member", "scope": f"org:{ORG}",
        "org_id": ORG, "operator_id": "9",
        "operator_type": "user", "operator_source": "jwt",
    }


def test_system_revoke_marks_system_actor_type(audit_env):
    service, writer = audit_env
    service.upsert_subject("grape:2")
    service.grant("grape:2", "org-member", f"org:{ORG}", granted_by="system")
    writer.events.clear()

    res = service.revoke("grape:2", "org-member", f"org:{ORG}",
                         operator_id="system", operator_type="system",
                         operator_source="system:reconcile")
    assert res["revoked"] == 1

    event = next(e for e in writer.events if e.event_type == "authz_revoke")
    row = event.to_row()
    assert event.actor.id == "system"
    assert event.actor.type == "system"
    assert row["actor_id"] == "system"
    assert row["actor_type"] == "system"
    assert row["operator_id"] == "system"
    assert row["user_id"] == "0"
    assert event.detail["operator_id"] == "system"
    assert event.detail["operator_type"] == "system"
    assert event.detail["operator_source"] == "system:reconcile"


def test_revoke_without_operator_records_unknown(audit_env, caplog):
    service, writer = audit_env
    service.upsert_subject("grape:2")
    service.grant("grape:2", "org-member", f"org:{ORG}", granted_by="system")
    writer.events.clear()

    with caplog.at_level("WARNING"):
        res = service.revoke("grape:2", "org-member", f"org:{ORG}")
    assert res["revoked"] == 1

    event = next(e for e in writer.events if e.event_type == "authz_revoke")
    assert event.actor.id == "unknown"
    assert event.actor.id != "system"
    assert event.actor.type == "user"
    assert event.detail["operator_id"] == "unknown"
    assert "revoke missing operator_id" in caplog.text


def test_grant_and_subject_upsert_audit_unchanged(audit_env):
    service, writer = audit_env
    service.upsert_subject("grape:5")
    assert service.get_subject("grape:5")
    service.grant("grape:5", "org-member", f"org:{ORG}", granted_by="7")

    created = next(e for e in writer.events if e.event_type == "authz_subject_created")
    created_row = created.to_row()
    assert created.detail == {"subject": "grape:5", "kind": "human", "origin": "system"}
    assert "operator_id" not in created.detail
    assert created.actor.id == "system"
    assert created.actor.type == "user"
    assert created_row["actor_id"] == "system"
    assert created_row["actor_type"] == "user"
    assert created_row["operator_id"] == "system"
    assert created_row["user_id"] == "0"

    grant = next(e for e in writer.events if e.event_type == "authz_grant")
    assert grant.detail["subject"] == "grape:5"
    assert grant.detail["bundle"] == "org-member"
    assert grant.detail["scope"] == f"org:{ORG}"
    assert grant.detail["granted_by"] == "7"
    assert grant.detail["operator_id"] == "7"
    assert grant.actor.id == "7"
    assert grant.actor.type == "user"


def test_default_grant_and_empty_granted_by_audit_match_baseline(audit_env):
    service, writer = audit_env
    service.upsert_subject("grape:6")
    service.grant("grape:6", "org-member", f"org:{ORG}")  # default granted_by="system"
    service.upsert_subject("grape:8")
    service.grant("grape:8", "org-member", f"org:{ORG}", granted_by="")

    grants = [e for e in writer.events if e.event_type == "authz_grant"]
    assert len(grants) == 2

    default_grant, empty_grant = grants
    assert default_grant.detail == {
        "subject": "grape:6", "bundle": "org-member", "scope": f"org:{ORG}",
        "org_id": ORG, "granted_by": "system", "operator_id": "system",
    }
    assert default_grant.actor.id == "system"
    assert default_grant.actor.type == "user"

    assert empty_grant.detail == {
        "subject": "grape:8", "bundle": "org-member", "scope": f"org:{ORG}",
        "org_id": ORG, "granted_by": "", "operator_id": "",
    }
    assert empty_grant.actor.id == "system"
    assert empty_grant.actor.type == "user"
    assert empty_grant.to_row()["operator_id"] == "system"


def test_api_key_grants_revoke_records_real_operator(api_client, monkeypatch):
    from src.api import authz_local, db_setup

    client, writer = api_client
    monkeypatch.setattr(db_setup, "db", SimpleNamespace(
        execute=lambda sql, params: SimpleNamespace(fetchone=lambda: ("9",)),
    ))
    monkeypatch.setattr(db_setup, "db_lock", threading.RLock())

    scope = f"org:{ORG}"
    suffix = hashlib.sha1(scope.encode("utf-8")).hexdigest()[:10]
    code = f"key-77-{suffix}"
    authz_local.upsert_subject("key:77", "service")
    authz_local.upsert_role(code, ORG, {"capabilities": ["repo.code.read"]})
    authz_local.grant(subject="key:77", bundle=code, scope=scope, org_id=ORG, granted_by="9")
    writer.events.clear()

    res = client.put("/api/authz/api-keys/77/grants", json={
        "org_id": ORG, "scope": scope, "capabilities": [],
    })
    assert res.status_code == 200, res.text
    assert res.json()["revoked"] is True

    revokes = [e for e in writer.events if e.event_type == "authz_revoke"]
    assert len(revokes) == 1
    event = revokes[0]
    assert event.actor.id == "9"
    assert event.actor.type == "user"
    assert event.detail["operator_id"] == "9"
    assert event.detail["operator_type"] == "user"
    assert event.detail["operator_source"] == "jwt"