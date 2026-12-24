
import os

import sys

import pytest

os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db"))

from fastapi.testclient import TestClient

from src.api.main import app

from src.kernel.session_manager import db, db_lock

from src.domains.mgmt.auth.password import hash_password

from src.kernel.auth_sdk.jwt_utils import create_access_token

client = TestClient(app)

def _jwt(user_id, username):
    with db_lock:
        c = db.cursor()
        c.execute("SELECT token_version FROM grape_accounts WHERE id=?", (user_id,))
        row = c.fetchone()
    ver = row[0] if row else 0
    return create_access_token(user_id, username, ver)

def _ensure_user(username="test_migrate_orgs"):
    from src.domains.mgmt.auth.grape_account_db import create_grape_account
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_accounts WHERE username=?", (username,))
        db.commit()
    acc = create_grape_account(username=username, email="", password="t123",
                              nickname=username)
    assert acc and acc.get("id"), "create_grape_account 未返回 uuid 主键（D105 第二批口径）"
    return acc["id"], username

def test_migrate_orgs_requires_auth():
    r = client.get("/api/repos/migrate-orgs")
    assert r.status_code == 401

def test_migrate_orgs_returns_structure():
    uid, username = _ensure_user()
    token = _jwt(uid, username)
    r = client.get("/api/repos/migrate-orgs",
                   headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert "orgs" in body and isinstance(body["orgs"], list)
    assert "personal" in body
    assert body["personal"] == username
    personal_in_orgs = [o for o in body["orgs"] if o.get("is_personal")]
    assert not personal_in_orgs, (
        f"orgs should not contain is_personal entries, got {personal_in_orgs}")
    if body["orgs"]:
        assert "login" in body["orgs"][0]
        assert "name" in body["orgs"][0]

def _ensure_personal_org(uid, username):
    with db_lock:
        c = db.cursor()
        c.execute("SELECT id FROM organization WHERE owner_id=? AND is_personal=1", (uid,))
        row = c.fetchone()
        if row:
            return row[0]
        c.execute("DELETE FROM organization WHERE slug=?", (f"{username}-personal",))
        db.commit()
    from src.domains.mgmt.user.org_db import create_org
    org = create_org(name=f"{username}'s Workspace", slug=f"{username}-personal",
                     owner_id=uid, is_personal=1)
    assert org and org.get("id"), "create_org 未返回 uuid 主键（D105 第三批口径）"
    return org["id"]

def _ensure_team_org(uid, name="Migrate Team Org", slug=None):
    slug = slug or f"team-{uid}-{abs(hash(name)) % 100000}"
    with db_lock:
        c = db.cursor()
        c.execute("SELECT id FROM organization WHERE slug=?", (slug,))
        row = c.fetchone()
        if row:
            org_id = row[0]
            c.execute("SELECT 1 FROM org_member WHERE org_id=? AND user_id=?",
                      (org_id, uid))
            if not c.fetchone():
                c.execute("INSERT INTO org_member (org_id, user_id, role) VALUES (?, ?, 'owner')",
                          (org_id, uid))
                db.commit()
            return org_id
        c.execute("DELETE FROM organization WHERE slug=?", (slug,))
        db.commit()
    from src.domains.mgmt.user.org_db import create_org
    org = create_org(name=name, slug=slug, owner_id=uid)
    assert org and org.get("id"), "create_org 未返回 uuid 主键（D105 第三批口径）"
    return org["id"]

def test_migrate_orgs_personal_org_excluded_from_orgs():
    uid, username = _ensure_user()
    _ensure_personal_org(uid, username)
    token = _jwt(uid, username)
    r = client.get("/api/repos/migrate-orgs",
                   headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200
    body = r.json()
    personal_orgs = [o for o in body["orgs"] if o.get("is_personal")]
    assert not personal_orgs, (
        f"orgs should NOT contain is_personal entries (covered by personal field), "
        f"got {personal_orgs}")

def test_migrate_orgs_personal_field_still_returned():
    uid, username = _ensure_user()
    _ensure_personal_org(uid, username)
    token = _jwt(uid, username)
    r = client.get("/api/repos/migrate-orgs",
                   headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200
    body = r.json()
    assert body["personal"] == username, (
        f"personal field should still be the username, got {body.get('personal')!r}")

def test_migrate_orgs_team_orgs_still_listed():
    uid, username = _ensure_user()
    _ensure_personal_org(uid, username)
    team_org_id = _ensure_team_org(uid, name="Issue593 Team", slug=f"issue593-team-{uid}")
    token = _jwt(uid, username)
    r = client.get("/api/repos/migrate-orgs",
                   headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200
    body = r.json()
    team_orgs = [o for o in body["orgs"] if not o.get("is_personal")]
    assert any(o.get("login") == f"issue593-team-{uid}" for o in team_orgs), (
        f"team org should be listed in orgs, got {body['orgs']}")
    personal_orgs = [o for o in body["orgs"] if o.get("is_personal")]
    assert not personal_orgs, (
        f"personal org should be filtered out, got {personal_orgs}")

def test_migrate_orgs_upstream_failure_502(monkeypatch):
    uid, username = _ensure_user()
    token = _jwt(uid, username)

    from src.kernel import session_manager as sm

    class _BoomLock:
        def __enter__(self):
            raise RuntimeError("DB connection lost")
        def __exit__(self, *a):
            pass

    original = sm.db_lock
    sm.db_lock = _BoomLock()
    try:
        r = client.get("/api/repos/migrate-orgs",
                       headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 502, r.text
        detail = r.json().get("detail") or r.json()
        assert detail.get("code") == 502
    finally:
        sm.db_lock = original

os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(
    os.path.dirname(__file__), "..", "data", "test_sessions.db"))
