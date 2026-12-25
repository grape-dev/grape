import os

import pytest

os.environ["DEVOPS_DB_PATH"] = os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db")

from fastapi.testclient import TestClient

from src.api.main import app
from src.kernel.session_manager import db, db_lock
from src.kernel.sandbox_uid import new_row_uid as _new_row_uid
from datetime import datetime, timezone


def _jwt_access_token(user_id, username):
    from src.kernel.auth_sdk.jwt_utils import create_access_token
    with db_lock:
        c = db.cursor()
        c.execute("SELECT token_version FROM grape_accounts WHERE id=?", (user_id,))
        row = c.fetchone()
    ver = row[0] if row else 0
    return create_access_token(user_id, username, ver)


def _ensure_table():
    with db_lock:
        c = db.cursor()
        c.execute("""CREATE TABLE IF NOT EXISTS grape_t_user_llm_credentials (
            id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL,
            provider VARCHAR(64) NOT NULL,
            api_key_enc TEXT NOT NULL,
            base_url VARCHAR(512) DEFAULT '',
            model VARCHAR(128) DEFAULT '',
            enabled INTEGER DEFAULT 1,
            key_version INTEGER DEFAULT 1,
            engine_type VARCHAR(64) NOT NULL DEFAULT 'common',
            created_at TEXT,
            updated_at TEXT,
            UNIQUE(user_id, engine_type))""")
        db.commit()


def _create_user(username):
    from src.domains.mgmt.auth.grape_account_db import create_grape_account, get_grape_account_by_username
    u = get_grape_account_by_username(username)
    if u:
        return u
    u = create_grape_account(username, f"{username}@example.com", "Test123456")
    assert u, f"create_grape_account failed for {username}"
    return u


_seq = iter(range(1000))


def _insert_cred(user_id, enabled=1):
    _now = datetime.now(timezone.utc).isoformat()
    cred_id = _new_row_uid()
    engine_type = f"toggle-test-{next(_seq)}"
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO grape_t_user_llm_credentials "
            "(id, user_id, provider, api_key_enc, base_url, model, enabled, engine_type, created_at, updated_at) "
            "VALUES (?, ?, 'openai', 'enc', '', 'gpt-4o', ?, ?, ?, ?)",
            (cred_id, user_id, enabled, engine_type, _now, _now))
        db.commit()
    return cred_id


@pytest.fixture(scope="module")
def client():
    _ensure_table()
    return TestClient(app)


@pytest.fixture(scope="module")
def owner_headers():
    u = _create_user("test_llm_toggle")
    token = _jwt_access_token(u["id"], u["username"])
    yield {"Authorization": f"Bearer {token}"}, u
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_t_user_llm_credentials WHERE user_id=?", (u["id"],))
        c.execute("DELETE FROM grape_accounts WHERE id=?", (u["id"],))
        db.commit()


@pytest.fixture(scope="module")
def other_headers():
    u = _create_user("test_llm_toggle_other")
    token = _jwt_access_token(u["id"], u["username"])
    yield {"Authorization": f"Bearer {token}"}, u
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_t_user_llm_credentials WHERE user_id=?", (u["id"],))
        c.execute("DELETE FROM grape_accounts WHERE id=?", (u["id"],))
        db.commit()


def _get_enabled(user_id, cred_id):
    with db_lock:
        c = db.cursor()
        c.execute("SELECT enabled FROM grape_t_user_llm_credentials WHERE id=? AND user_id=?",
                  (cred_id, user_id))
        row = c.fetchone()
    return row[0] if row else None


class TestToggleUserLlmCredential:

    def test_toggle_disable_then_enable(self, client, owner_headers):
        headers, u = owner_headers
        cred_id = _insert_cred(u["id"], enabled=1)
        r = client.put(f"/api/settings/llm-credentials/{cred_id}/toggle",
                       json={"enabled": False}, headers=headers)
        assert r.status_code == 200, r.text
        assert _get_enabled(u["id"], cred_id) == 0
        r = client.put(f"/api/settings/llm-credentials/{cred_id}/toggle",
                       json={"enabled": True}, headers=headers)
        assert r.status_code == 200, r.text
        assert _get_enabled(u["id"], cred_id) == 1

    def test_toggle_updates_updated_at(self, client, owner_headers):
        headers, u = owner_headers
        cred_id = _insert_cred(u["id"], enabled=1)
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE grape_t_user_llm_credentials SET updated_at='2000-01-01T00:00:00+00:00' WHERE id=?", (cred_id,))
            db.commit()
        r = client.put(f"/api/settings/llm-credentials/{cred_id}/toggle",
                       json={"enabled": False}, headers=headers)
        assert r.status_code == 200
        with db_lock:
            c = db.cursor()
            c.execute("SELECT updated_at FROM grape_t_user_llm_credentials WHERE id=?", (cred_id,))
            assert c.fetchone()[0] != "2000-01-01T00:00:00+00:00"

    def test_toggle_not_found(self, client, owner_headers):
        headers, _ = owner_headers
        r = client.put("/api/settings/llm-credentials/does-not-exist/toggle",
                       json={"enabled": True}, headers=headers)
        assert r.status_code == 404

    def test_toggle_cannot_touch_others_credential(self, client, owner_headers, other_headers):
        headers, u = owner_headers
        cred_id = _insert_cred(u["id"], enabled=1)
        other_h, other_u = other_headers
        r = client.put(f"/api/settings/llm-credentials/{cred_id}/toggle",
                       json={"enabled": False}, headers=other_h)
        assert r.status_code == 404
        assert _get_enabled(u["id"], cred_id) == 1

    def test_toggle_requires_auth(self, client, owner_headers):
        headers, u = owner_headers
        cred_id = _insert_cred(u["id"], enabled=1)
        r = client.put(f"/api/settings/llm-credentials/{cred_id}/toggle",
                       json={"enabled": True})
        assert r.status_code == 401

    def test_list_reflects_toggle_state(self, client, owner_headers):
        headers, u = owner_headers
        cred_id = _insert_cred(u["id"], enabled=1)
        client.put(f"/api/settings/llm-credentials/{cred_id}/toggle",
                   json={"enabled": False}, headers=headers)
        r = client.get("/api/settings/llm-credentials", headers=headers)
        assert r.status_code == 200
        mine = [c for c in r.json()["credentials"] if c["id"] == cred_id]
        assert mine and mine[0]["enabled"] == 0


    def test_toggle_writes_audit_log(self, client, owner_headers, monkeypatch):
        from src.domains.mgmt.auth import audit as _audit
        headers, u = owner_headers
        cred_id = _insert_cred(u["id"], enabled=1)
        calls = []
        monkeypatch.setattr(_audit, "log_audit",
                            lambda *a, **k: calls.append((a, k)))
        r = client.put(f"/api/settings/llm-credentials/{cred_id}/toggle",
                       json={"enabled": False}, headers=headers)
        assert r.status_code == 200, r.text
        assert calls, "toggle 必须写审计日志（QA M2）"
        args, kwargs = calls[0]
        assert args[0] == "llm_credential_toggle"
        assert kwargs.get("detail", {}).get("cred_id") == str(cred_id)
        assert "api_key" not in str(kwargs.get("detail"))
