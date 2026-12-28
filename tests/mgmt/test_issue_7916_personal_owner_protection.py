"""Issue #7916: personal space owner protection and recovery entrypoint."""

from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from fastapi.testclient import TestClient

from src.api.deps import get_current_user_or_api_key, get_current_user_or_api_key_or_admin
from src.api.main import app
from src.kernel.session_manager import db, db_lock

OWNER = "7916owner"
OTHER = "7916other"
TEAM_OWNER = "7916team"
TEAM_MEMBER = "7916member"
ALL_USERS = (OWNER, OTHER, TEAM_OWNER, TEAM_MEMBER)


@pytest.fixture(scope="session", autouse=True)
def _ensure_tables():
    from src.api import db_setup

    db_setup.init_database()


@pytest.fixture()
def authz(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPE_AUTHZ_DB", str(tmp_path / "authz.sqlite"))
    from src.domains.authz import db as azdb, service

    azdb.reset()
    azdb.init()
    service.seed_min()
    yield service
    azdb.reset()


@pytest.fixture(autouse=True)
def _clean_db():
    _cleanup()
    yield
    _cleanup()


def _cleanup() -> None:
    with db_lock:
        c = db.cursor()
        org_ids = [r[0] for r in c.execute(
            "SELECT id FROM organization WHERE owner_id IN (?,?,?,?)", ALL_USERS
        ).fetchall()]
        for org_id in org_ids:
            c.execute("DELETE FROM org_member WHERE org_id=?", (org_id,))
            c.execute("DELETE FROM grape_t_org_context WHERE org_id=?", (org_id,))
        c.execute("DELETE FROM organization WHERE owner_id IN (?,?,?,?)", ALL_USERS)
        db.commit()


def _seed_org(owner_id: str, *, is_personal: int) -> str:
    from src.domains.mgmt.user.org_db import create_org

    org = create_org(name=f"org-{owner_id}", slug=f"org-{owner_id}", owner_id=owner_id,
                     is_personal=is_personal)
    assert org
    return org["id"]


def _client(monkeypatch, user: dict):
    monkeypatch.setattr(
        "src.api.deps.get_user_token_with_refresh", lambda *a, **kw: "tk_test", raising=False
    )
    app.dependency_overrides[get_current_user_or_api_key] = lambda: user
    app.dependency_overrides[get_current_user_or_api_key_or_admin] = lambda: user
    return TestClient(app)


@pytest.fixture(autouse=True)
def _clear_overrides():
    yield
    app.dependency_overrides.pop(get_current_user_or_api_key, None)
    app.dependency_overrides.pop(get_current_user_or_api_key_or_admin, None)


def _owner(uid: str) -> dict:
    return {"id": uid, "username": uid, "auth_type": "jwt"}


def _admin() -> dict:
    return {"id": "admin-7916", "username": "admin", "auth_type": "jwt", "token_type": "admin"}


def _revoke_binding_direct(service, org_id: str, subject_ref: str, bundle_code: str) -> None:
    from src.domains.authz import db as azdb

    sub = service.get_subject(subject_ref)
    bundle = service.get_bundle(bundle_code, org_id) or service.get_bundle(bundle_code, "")
    assert sub and bundle
    c = azdb.conn()
    c.execute(
        "UPDATE grape_t_auth_binding SET status='revoked', revoked_at=9999999999, valid_until=9999999999, active_flag=NULL"
        " WHERE subject_id=? AND bundle_id=? AND scope_ref=? AND status='active'",
        (sub["id"], bundle["id"], f"org:{org_id}"),
    )
    c.commit()


def test_personal_owner_status_and_restore_owner_self_service(authz, monkeypatch):
    service = authz
    org_id = _seed_org(OWNER, is_personal=1)
    owner = _client(monkeypatch, _owner(OWNER))

    status = owner.get(f"/api/orgs/{org_id}/personal-owner")
    assert status.status_code == 200
    body = status.json()
    assert body["is_personal"] is True and body["owner_id"] == OWNER
    assert body["needs_restore"] is False and body["has_personal_owner_binding"] is True

    _revoke_binding_direct(service, org_id, f"grape:{OWNER}", "personal-owner")
    status = owner.get(f"/api/orgs/{org_id}/personal-owner")
    assert status.status_code == 200
    assert status.json()["needs_restore"] is True
    assert status.json()["can_restore"] is True

    denied = _client(monkeypatch, _owner(OTHER))
    assert denied.get(f"/api/orgs/{org_id}/personal-owner").status_code == 403
    assert denied.post(f"/api/orgs/{org_id}/personal-owner/restore").status_code == 403

    owner = _client(monkeypatch, _owner(OWNER))
    restored = owner.post(f"/api/orgs/{org_id}/personal-owner/restore")
    assert restored.status_code == 200
    assert restored.json()["restored"] is True
    assert restored.json()["needs_restore"] is False
    assert service.decide({
        "subject": f"grape:{OWNER}", "capability": "org.member.read",
        "scope": f"org:{org_id}", "credential": {"kind": "jwt"},
    })["allow"] is True

    again = owner.post(f"/api/orgs/{org_id}/personal-owner/restore")
    assert again.status_code == 200
    assert again.json()["restored"] is False
    assert again.json()["needs_restore"] is False


def test_personal_owner_restore_platform_admin_fallback(authz, monkeypatch):
    service = authz
    org_id = _seed_org(OWNER, is_personal=1)
    _revoke_binding_direct(service, org_id, f"grape:{OWNER}", "personal-owner")

    admin = _client(monkeypatch, _admin())
    status = admin.get(f"/api/orgs/{org_id}/personal-owner")
    assert status.status_code == 200
    assert status.json()["needs_restore"] is True
    restored = admin.post(f"/api/orgs/{org_id}/personal-owner/restore")
    assert restored.status_code == 200
    assert restored.json()["restored"] is True
    assert restored.json()["needs_restore"] is False


def test_personal_owner_write_paths_are_rejected(authz, monkeypatch):
    org_id = _seed_org(OWNER, is_personal=1)
    owner = _client(monkeypatch, _owner(OWNER))

    patch = owner.patch(f"/api/orgs/{org_id}/members/{OWNER}", json={"role": "admin"})
    assert patch.status_code == 400
    assert patch.json()["detail"]["error_code"] == "OWNER_ROLE_IMMUTABLE"

    delete = owner.delete(f"/api/orgs/{org_id}/members/{OWNER}")
    assert delete.status_code == 400
    assert delete.json()["detail"]["error_code"] == "PERSONAL_OWNER_PROTECTED"

    leave = owner.post(f"/api/orgs/{org_id}/leave")
    assert leave.status_code == 400
    assert leave.json()["detail"]["error_code"] == "PERSONAL_OWNER_PROTECTED"

    transfer = owner.post(f"/api/orgs/{org_id}/transfer-owner",
                          json={"user_id": OTHER})
    assert transfer.status_code == 400
    assert transfer.json()["detail"]["error_code"] == "PERSONAL_OWNER_PROTECTED"

    from src.domains.mgmt.user.org_db import get_member_role

    assert get_member_role(OWNER, org_id) == "owner"
    from src.api import authz_local

    rows = authz_local.list_bindings(scope_ref=f"org:{org_id}", subject_ref=f"grape:{OWNER}")
    assert any(r["bundle_code"] == "personal-owner" and r["status"] == "active" for r in rows)


def test_team_owner_role_change_is_rejected_and_team_transfer_still_works(authz, monkeypatch):
    org_id = _seed_org(TEAM_OWNER, is_personal=0)
    from src.domains.mgmt.user.org_db import add_org_member, get_member_role

    add_org_member(org_id, TEAM_MEMBER, "admin")
    owner = _client(monkeypatch, _owner(TEAM_OWNER))
    patch = owner.patch(f"/api/orgs/{org_id}/members/{TEAM_OWNER}", json={"role": "admin"})
    assert patch.status_code == 400
    assert patch.json()["detail"]["error_code"] == "OWNER_ROLE_IMMUTABLE"
    transfer = owner.post(f"/api/orgs/{org_id}/transfer-owner",
                          json={"user_id": TEAM_MEMBER})
    assert transfer.status_code == 200
    assert get_member_role(TEAM_MEMBER, org_id) == "owner"
