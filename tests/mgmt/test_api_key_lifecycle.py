import uuid

import pytest
from fastapi.testclient import TestClient

from src.api.main import app
from src.kernel.auth_sdk.jwt_utils import create_access_token
from src.kernel.auth_sdk import auth_token
from src.domains.mgmt.user import db as user_db
from src.domains.mgmt.auth import grape_account_db
from src.domains.mgmt.auth.grape_account_db import get_token_version
from src.kernel.session_manager import db, db_lock


@pytest.fixture(autouse=True)
def _clean_token_tables():
    with db_lock:
        db.cursor().execute("DELETE FROM api_tokens WHERE user_id IN (SELECT id FROM grape_accounts WHERE username LIKE 'test_%' OR username LIKE 'tc_%')")
        db.cursor().execute("DELETE FROM session_api_tokens WHERE id LIKE 'test_%' OR id LIKE 'sess_%' OR session_key LIKE 'test_%'")
        db.commit()
    yield


def _make_user(username: str = "tester69") -> dict:
    return grape_account_db.create_grape_account(f"{username}_{uuid.uuid4().hex[:8]}", email=None, password="pw")


def _jwt_token(user: dict) -> str:
    return create_access_token(user["id"], user["username"], get_token_version(user["id"]))


_VALID_UNTIL = "2099-01-01T00:00:00+00:00"


client = TestClient(app)



def test_create_api_key_returns_plaintext_once():
    user = _make_user()
    resp = client.post(
        "/api/settings/api-keys",
        json={"name": "CI Pipeline", "valid_until": _VALID_UNTIL},
        headers={"Authorization": f"Bearer {_jwt_token(user)}"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["key"].startswith("grape_")
    assert data["name"] == "CI Pipeline"
    assert "id" in data


def test_create_api_key_empty_name_rejected():
    user = _make_user()
    resp = client.post(
        "/api/settings/api-keys",
        json={"name": "", "valid_until": _VALID_UNTIL},
        headers={"Authorization": f"Bearer {_jwt_token(user)}"},
    )
    assert resp.status_code == 400


def test_create_api_key_no_auth_rejected():
    resp = client.post("/api/settings/api-keys", json={"name": "test", "valid_until": _VALID_UNTIL})
    assert resp.status_code == 401



def test_list_api_keys_no_plaintext():
    user = _make_user()
    for name in ["key-a", "key-b"]:
        client.post(
            "/api/settings/api-keys",
            json={"name": name, "valid_until": _VALID_UNTIL},
            headers={"Authorization": f"Bearer {_jwt_token(user)}"},
        )
    resp = client.get(
        "/api/settings/api-keys",
        headers={"Authorization": f"Bearer {_jwt_token(user)}"},
    )
    assert resp.status_code == 200
    keys = resp.json()["keys"]
    assert len(keys) == 2
    for k in keys:
        assert "key" not in k
        assert "token" not in k
        assert "sha256" not in k
        assert "name" in k
        assert "id" in k


def test_list_api_keys_user_isolation():
    user_a = _make_user("userA")
    user_b = _make_user("userB")
    client.post(
        "/api/settings/api-keys",
        json={"name": "key-a", "valid_until": _VALID_UNTIL},
        headers={"Authorization": f"Bearer {_jwt_token(user_a)}"},
    )
    resp = client.get(
        "/api/settings/api-keys",
        headers={"Authorization": f"Bearer {_jwt_token(user_b)}"},
    )
    assert resp.status_code == 200
    assert len(resp.json()["keys"]) == 0


def test_list_api_keys_time_field_shapes():
    user = _make_user()
    created = client.post(
        "/api/settings/api-keys",
        json={"name": "norm", "valid_until": _VALID_UNTIL},
        headers={"Authorization": f"Bearer {_jwt_token(user)}"},
    )
    assert created.status_code == 200, created.text

    raw_ts = "1794094387"
    with db_lock:
        db.cursor().execute(
            "UPDATE api_tokens SET last_used_at=? WHERE user_id=?", (raw_ts, user["id"])
        )
        db.commit()

    resp = client.get(
        "/api/settings/api-keys",
        headers={"Authorization": f"Bearer {_jwt_token(user)}"},
    )
    assert resp.status_code == 200
    keys = resp.json()["keys"]
    target = [k for k in keys if k["name"] == "norm"]
    assert target, f"norm key not found: {keys}"
    k = target[0]

    assert k["last_used_at"] == "2026-11-07T23:33:07+00:00", k["last_used_at"]
    assert isinstance(k["created_at"], str) and k["created_at"].endswith("+00:00"), k["created_at"]


def test_list_api_keys_zero_last_used_as_none():
    user = _make_user()
    created = client.post(
        "/api/settings/api-keys",
        json={"name": "zero", "valid_until": _VALID_UNTIL},
        headers={"Authorization": f"Bearer {_jwt_token(user)}"},
    )
    assert created.status_code == 200, created.text
    with db_lock:
        db.cursor().execute(
            "UPDATE api_tokens SET last_used_at=? WHERE user_id=?", ("0", user["id"])
        )
        db.commit()
    resp = client.get(
        "/api/settings/api-keys",
        headers={"Authorization": f"Bearer {_jwt_token(user)}"},
    )
    assert resp.status_code == 200
    target = [k for k in resp.json()["keys"] if k["name"] == "zero"]
    assert target and target[0]["last_used_at"] is None, target


def test_list_api_keys_malformed_numeric_last_used_does_not_500():
    user = _make_user()
    created = client.post(
        "/api/settings/api-keys",
        json={"name": "weird", "valid_until": _VALID_UNTIL},
        headers={"Authorization": f"Bearer {_jwt_token(user)}"},
    )
    assert created.status_code == 200, created.text
    for raw in ("²", "--1"):
        with db_lock:
            db.cursor().execute(
                "UPDATE api_tokens SET last_used_at=? WHERE user_id=?", (raw, user["id"])
            )
            db.commit()
        resp = client.get(
            "/api/settings/api-keys",
            headers={"Authorization": f"Bearer {_jwt_token(user)}"},
        )
        assert resp.status_code == 200, (raw, resp.text)


def test_verify_api_token_writes_utc_iso_last_used():
    """使用 API Key 后 last_used_at 写入 UTC ISO，列表接口原样归一输出。"""
    user = _make_user()
    create_resp = client.post(
        "/api/settings/api-keys",
        json={"name": "touch", "valid_until": _VALID_UNTIL},
        headers={"Authorization": f"Bearer {_jwt_token(user)}"},
    )
    assert create_resp.status_code == 200, create_resp.text
    plaintext = create_resp.json()["key"]

    profile_resp = client.get(
        "/api/auth/profile",
        headers={"Authorization": f"Bearer {plaintext}"},
    )
    assert profile_resp.status_code == 200, profile_resp.text

    with db_lock:
        row = db.cursor().execute(
            "SELECT last_used_at FROM api_tokens WHERE user_id=? AND name=?", (user["id"], "touch")
        ).fetchone()
    assert row and isinstance(row[0], str) and row[0].endswith("+00:00"), row

    list_resp = client.get(
        "/api/settings/api-keys",
        headers={"Authorization": f"Bearer {_jwt_token(user)}"},
    )
    assert list_resp.status_code == 200
    target = [k for k in list_resp.json()["keys"] if k["name"] == "touch"]
    assert target and target[0]["last_used_at"] == row[0], target


def test_list_api_keys_unused_last_used_none():
    user = _make_user()
    created = client.post(
        "/api/settings/api-keys",
        json={"name": "unused", "valid_until": _VALID_UNTIL},
        headers={"Authorization": f"Bearer {_jwt_token(user)}"},
    )
    assert created.status_code == 200, created.text

    resp = client.get(
        "/api/settings/api-keys",
        headers={"Authorization": f"Bearer {_jwt_token(user)}"},
    )
    assert resp.status_code == 200
    target = [k for k in resp.json()["keys"] if k["name"] == "unused"]
    assert target, "unused key not found"
    assert target[0]["last_used_at"] is None



def test_revoke_api_key_immediate_invalidation():
    user = _make_user()
    create_resp = client.post(
        "/api/settings/api-keys",
        json={"name": "to-revoke", "valid_until": _VALID_UNTIL},
        headers={"Authorization": f"Bearer {_jwt_token(user)}"},
    )
    plaintext = create_resp.json()["key"]
    key_id = create_resp.json()["id"]

    profile_resp = client.get(
        "/api/auth/profile",
        headers={"Authorization": f"Bearer {plaintext}"},
    )
    assert profile_resp.status_code == 200
    assert profile_resp.json()["username"] == user["username"]

    revoke_resp = client.delete(
        f"/api/settings/api-keys/{key_id}",
        headers={"Authorization": f"Bearer {_jwt_token(user)}"},
    )
    assert revoke_resp.status_code == 200

    revoked_resp = client.get(
        "/api/auth/profile",
        headers={"Authorization": f"Bearer {plaintext}"},
    )
    assert revoked_resp.status_code == 401


def test_revoke_nonexistent_key_returns_404():
    user = _make_user()
    resp = client.delete(
        "/api/settings/api-keys/99999",
        headers={"Authorization": f"Bearer {_jwt_token(user)}"},
    )
    assert resp.status_code == 404


def test_revoke_other_users_key_returns_404():
    user_a = _make_user("ownerA")
    user_b = _make_user("ownerB")
    create_resp = client.post(
        "/api/settings/api-keys",
        json={"name": "b-key", "valid_until": _VALID_UNTIL},
        headers={"Authorization": f"Bearer {_jwt_token(user_b)}"},
    )
    key_id = create_resp.json()["id"]
    resp = client.delete(
        f"/api/settings/api-keys/{key_id}",
        headers={"Authorization": f"Bearer {_jwt_token(user_a)}"},
    )
    assert resp.status_code == 404



def test_api_key_can_manage_api_keys():
    user = _make_user()
    bootstrap_resp = client.post(
        "/api/settings/api-keys",
        json={"name": "bootstrap-actor", "valid_until": _VALID_UNTIL},
        headers={"Authorization": f"Bearer {_jwt_token(user)}"},
    )
    assert bootstrap_resp.status_code == 200
    api_headers = {"Authorization": f"Bearer {bootstrap_resp.json()['key']}"}

    create_resp = client.post(
        "/api/settings/api-keys",
        json={"name": "created-via-api-key", "valid_until": _VALID_UNTIL},
        headers=api_headers,
    )
    assert create_resp.status_code == 200
    created_id = create_resp.json()["id"]

    list_resp = client.get("/api/settings/api-keys", headers=api_headers)
    assert list_resp.status_code == 200
    list_payload = list_resp.json()
    names = {k["name"] for k in list_payload["keys"]}
    assert {"bootstrap-actor", "created-via-api-key"} <= names
    assert "expiring_soon_days" in list_payload
    assert list_payload["expiring_soon_days"] is None

    revoke_resp = client.delete(f"/api/settings/api-keys/{created_id}", headers=api_headers)
    assert revoke_resp.status_code == 200


def test_profile_with_api_key():
    user = _make_user()
    create_resp = client.post(
        "/api/settings/api-keys",
        json={"name": "profile-test", "valid_until": _VALID_UNTIL},
        headers={"Authorization": f"Bearer {_jwt_token(user)}"},
    )
    plaintext = create_resp.json()["key"]

    resp = client.get(
        "/api/auth/profile",
        headers={"Authorization": f"Bearer {plaintext}"},
    )
    assert resp.status_code == 200
    assert resp.json()["username"] == user["username"]


def test_profile_with_jwt_regression():
    user = _make_user()
    resp = client.get(
        "/api/auth/profile",
        headers={"Authorization": f"Bearer {_jwt_token(user)}"},
    )
    assert resp.status_code == 200
    assert resp.json()["username"] == user["username"]


def test_profile_with_invalid_token_returns_401():
    resp = client.get(
        "/api/auth/profile",
        headers={"Authorization": "Bearer grape_invalid_fake_token_xxx"},
    )
    assert resp.status_code == 401



def test_plaintext_not_in_database():
    user = _make_user()
    create_resp = client.post(
        "/api/settings/api-keys",
        json={"name": "no-plaintext", "valid_until": _VALID_UNTIL},
        headers={"Authorization": f"Bearer {_jwt_token(user)}"},
    )
    plaintext = create_resp.json()["key"]

    with db_lock:
        c = db.cursor()
        c.execute("SELECT token_sha256, name FROM api_tokens WHERE user_id=?", (user["id"],))
        rows = c.fetchall()

    assert len(rows) == 1
    stored_hash = rows[0][0]
    assert plaintext not in stored_hash
    assert plaintext not in str(rows)
    import hashlib
    assert stored_hash == hashlib.sha256(plaintext.encode()).hexdigest()

def test_create_api_key_defaults_to_90_days_when_valid_until_absent():
    from datetime import datetime, timedelta, timezone

    user = _make_user()
    for i, body in enumerate(({"name": "no-expiry"}, {"name": "empty-expiry", "valid_until": ""})):
        before = datetime.now(timezone.utc)
        resp = client.post(
            "/api/settings/api-keys", json=body,
            headers={"Authorization": f"Bearer {_jwt_token(user)}"},
        )
        assert resp.status_code == 200
        valid_until = datetime.fromisoformat(resp.json()["valid_until"])
        assert before + timedelta(days=90) - timedelta(minutes=1) <= valid_until \
            <= datetime.now(timezone.utc) + timedelta(days=90, minutes=1)


def test_create_api_key_rejects_invalid_valid_until():
    user = _make_user()
    resp = client.post(
        "/api/settings/api-keys",
        json={"name": "bad-expiry", "valid_until": "not-a-date"},
        headers={"Authorization": f"Bearer {_jwt_token(user)}"},
    )
    assert resp.status_code == 400
    assert resp.json()["detail"]["error_code"] == "VALID_UNTIL_INVALID"


def test_create_api_key_rejects_past_valid_until():
    user = _make_user()
    resp = client.post(
        "/api/settings/api-keys",
        json={"name": "past-expiry", "valid_until": "2020-01-01T00:00:00+00:00"},
        headers={"Authorization": f"Bearer {_jwt_token(user)}"},
    )
    assert resp.status_code == 400
    assert resp.json()["detail"]["error_code"] == "VALID_UNTIL_INVALID"


def test_create_api_key_applies_owner_allowed_scoped_grants(monkeypatch):
    from src.api import authz_local

    user = _make_user()
    role_calls = []
    grant_calls = []

    scope_calls = []

    def fake_effective_capabilities(*, subject, scope, credential_kind="jwt", tier="write"):
        scope_calls.append((subject, scope))
        return {"repo.code.read"}

    def fake_upsert_role(code, org_id, payload):
        role_calls.append((code, org_id, payload["capabilities"]))

    def fake_grant(**kwargs):
        grant_calls.append(kwargs)

    monkeypatch.setattr(authz_local, "effective_capabilities", fake_effective_capabilities)
    monkeypatch.setattr(authz_local, "upsert_role", fake_upsert_role)
    monkeypatch.setattr(authz_local, "grant", fake_grant)
    resp = client.post(
        "/api/settings/api-keys",
        json={
            "name": "scoped-default",
            "valid_until": _VALID_UNTIL,
            "grants": [{
                "org_id": "org-1",
                "scope": "org:org-1/repo:demo",
                "capabilities": ["repo.code.read", "repo.code.push"],
            }],
        },
        headers={"Authorization": f"Bearer {_jwt_token(user)}"},
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["permission_status"] == "granted"
    assert data["grant_count"] == 1
    assert data["granted_scopes"] == ["org:org-1/repo:demo"]
    assert scope_calls == [(f"grape:{user['id']}", "org:org-1/repo:demo")]
    assert len(role_calls) == 1 and role_calls[0][2] == ["repo.code.read"]
    assert len(grant_calls) == 1
    assert grant_calls[0]["scope"] == "org:org-1/repo:demo"
    assert grant_calls[0]["subject"] == f"key:{data['id']}"


def test_api_key_cannot_create_key_with_grants():
    user = _make_user()
    bootstrap_resp = client.post(
        "/api/settings/api-keys",
        json={"name": "bootstrap-actor", "valid_until": _VALID_UNTIL},
        headers={"Authorization": f"Bearer {_jwt_token(user)}"},
    )
    assert bootstrap_resp.status_code == 200
    api_headers = {"Authorization": f"Bearer {bootstrap_resp.json()['key']}"}
    resp = client.post(
        "/api/settings/api-keys",
        json={
            "name": "escalated",
            "valid_until": _VALID_UNTIL,
            "grants": [{
                "org_id": "org-1",
                "scope": "org:org-1/repo:demo",
                "capabilities": ["repo.code.read"],
            }],
        },
        headers=api_headers,
    )
    assert resp.status_code == 403, resp.text
    assert resp.json()["detail"]["error_code"] == "API_KEY_MANAGEMENT_REQUIRES_JWT"
    with db_lock:
        row = db.cursor().execute(
            "SELECT COUNT(*) FROM api_tokens WHERE user_id=? AND name='escalated'",
            (user["id"],),
        ).fetchone()
    assert row[0] == 0


def test_create_api_key_rejects_grant_scope_outside_org_boundary():
    user = _make_user()
    resp = client.post(
        "/api/settings/api-keys",
        json={
            "name": "bad-scope",
            "valid_until": _VALID_UNTIL,
            "grants": [{
                "org_id": "org-1",
                "scope": "org:org-10/repo:demo",
                "capabilities": ["repo.code.read"],
            }],
        },
        headers={"Authorization": f"Bearer {_jwt_token(user)}"},
    )
    assert resp.status_code == 400
    assert resp.json()["detail"]["error_code"] == "API_KEY_GRANT_SCOPE_INVALID"
