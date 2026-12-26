"""Issue #7540: provider-configs endpoint auth/empty/4xx contracts (no 5xx)."""
from __future__ import annotations

import hashlib
import json
import secrets

import pytest
from fastapi.testclient import TestClient

from src.api.main import app
from src.kernel.session_manager import db, db_lock


def _new_cred(scope="system"):
    token = "rta_" + secrets.token_urlsafe(24)
    name = f"i7540_{scope}_{secrets.token_hex(4)}"
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO runtime_credentials (token_hash, name, scope, status) "
                  "VALUES (?,?,?,?)",
                  (hashlib.sha256(token.encode()).hexdigest(), name, scope, "active"))
        db.commit()
        cid = c.execute("SELECT last_insert_rowid()").fetchone()[0]
    return token, cid, name


@pytest.fixture()
def cleanup():
    created = []
    yield created
    with db_lock:
        c = db.cursor()
        for cid in created:
            c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE runtime_credential_id=?", (cid,))
        c.execute("DELETE FROM runtime_credentials WHERE name LIKE 'i7540_%'")
        db.commit()


def _seed_provider(cid, extra_json='{}', api_key_enc=''):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO grape_t_sandbox_provider_config "
            "(platform, endpoint, api_key_enc, extra_config, enabled, runtime_credential_id) "
            "VALUES (?,?,?,?,1,?)",
            ("devbox", "https://devbox.example.invalid", api_key_enc, extra_json, cid))
        db.commit()


def test_forged_rta_returns_401_on_provider_configs_and_sandbox_count():
    client = TestClient(app)
    headers = {"Authorization": "Bearer rta_forged_7540"}
    for path in ("/api/runtime/provider-configs",
                 "/api/runtime/provider-configs/not-a-provider/active-sandboxes"):
        resp = client.get(path, headers=headers)
        assert resp.status_code == 401, (path, resp.text)


def test_unbound_credential_gets_200_empty_and_invalid_provider_is_4xx(cleanup):
    token, cid, _name = _new_cred("user")
    cleanup.append(cid)
    client = TestClient(app)
    headers = {"Authorization": f"Bearer {token}"}
    resp = client.get("/api/runtime/provider-configs", headers=headers)
    assert resp.status_code == 200, resp.text
    assert resp.json()["providers"] == []
    bad = client.get("/api/runtime/provider-configs/missing/active-sandboxes", headers=headers)
    assert 400 <= bad.status_code < 500, bad.text
    assert bad.status_code != 500


def test_provider_configs_tolerates_malformed_rows_without_5xx(cleanup):
    token, cid, _name = _new_cred("system")
    cleanup.append(cid)
    _seed_provider(cid, extra_json="{bad-json", api_key_enc="not-a-ciphertext")
    client = TestClient(app)
    resp = client.get("/api/runtime/provider-configs",
                      headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200, resp.text
    assert isinstance(resp.json()["providers"], list)
