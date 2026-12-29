import hashlib
import json
import os
import sys
import uuid

import pytest
from fastapi import FastAPI, HTTPException
from starlette.requests import Request
from starlette.testclient import TestClient

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.routes import runtime as rt
from src.domains.runtime.engine import agent as agent_mod

USER = {"id": 8051, "username": "t8051", "org_id": ""}


def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_runtimes WHERE name LIKE 't8051-%'")
        c.execute("DELETE FROM runtime_credentials WHERE name LIKE 't8051-%'")
        db.commit()


@pytest.fixture(autouse=True)
def _isolated():
    _clean()
    yield
    _clean()


def _mk_credential(token, *, status="active", name=None, scope="global",
                   rejected_at="", reject_reason="", reset_at=""):
    name = name or f"t8051-{uuid.uuid4().hex[:8]}"
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO runtime_credentials (token_hash, name, device_name, scope, "
            "owner_name, status, last_seen_at, credential_rejected_at, "
            "credential_reject_reason, credential_state_reset_at) "
            "VALUES (?,?,?,?,?,?, '', ?, ?, ?)",
            (hashlib.sha256(token.encode()).hexdigest(), name, name, scope,
             USER["username"], status, rejected_at, reject_reason, reset_at))
        cid = c.lastrowid
        db.commit()
    return cid, name


def _mk_credential_raw(token, *, status="active", name=None, scope="global",
                       rejected_at="", reject_reason="", reset_at=""):
    name = name or f"t8051-{uuid.uuid4().hex[:8]}"
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO runtime_credentials (token_hash, name, device_name, scope, "
            "owner_name, status, last_seen_at, credential_rejected_at, "
            "credential_reject_reason, credential_state_reset_at) "
            "VALUES (?,?,?,?,?,?, '', ?, ?, ?)",
            (hashlib.sha256(token.encode()).hexdigest(), name, name, scope,
             USER["username"], status, rejected_at, reject_reason, reset_at))
        cid = c.lastrowid
        c.execute(
            "INSERT INTO agent_runtimes (credential_id, name, status, healthy, "
            "installed, scope, last_seen_at) VALUES (?,?, 'offline', 0, 1, ?, '')",
            (cid, f"t8051-engine-{uuid.uuid4().hex[:6]}", scope))
        rid = c.lastrowid
        db.commit()
    return cid, rid, name


def _req(path="/api/runtime/register", method="POST", token=""):
    headers = [(b"authorization", f"Bearer {token}".encode())] if token else []
    return Request({
        "type": "http", "method": method, "path": path, "headers": headers,
        "query_string": b"", "client": ("192.0.2.10", 43210),
        "server": ("testserver", 80), "scheme": "http",
    })


class TestRejectStateRecording:

    def test_revoked_credential_reject_records_time_and_reason(self):
        token = "rta_8051_revoked_" + uuid.uuid4().hex[:8]
        cid, _rid, _name = _mk_credential_raw(token, status="revoked")
        with pytest.raises(HTTPException) as ei:
            rt._auth_credential(_req(token=token))
        assert ei.value.status_code == 401
        assert ei.value.detail["error_code"] == "RUNTIME_CREDENTIAL_INVALID"
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT credential_rejected_at, credential_reject_reason "
                "FROM runtime_credentials WHERE id=?", (cid,))
            rejected_at, reason = c.fetchone()
        assert rejected_at, "credential_rejected_at must be recorded"
        assert reason == "inactive"

    def test_register_success_clears_reject_state(self):
        token = "rta_8051_clear_" + uuid.uuid4().hex[:8]
        cid, _rid, _name = _mk_credential_raw(
            token, status="active",
            rejected_at="2026-12-19T13:54:18+00:00", reject_reason="inactive")
        from src.domains.runtime.routes.runtime import router

        app = FastAPI()
        app.include_router(router)
        client = TestClient(app)
        resp = client.post(
            "/api/runtime/register",
            json={"device_name": "worker-8051", "runtimes": [{"name": "t8051-eng"}]},
            headers={"Authorization": f"Bearer {token}"})
        assert resp.status_code == 200, resp.text
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT credential_rejected_at, credential_reject_reason "
                "FROM runtime_credentials WHERE id=?", (cid,))
            rejected_at, reason = c.fetchone()
        assert rejected_at == ""
        assert reason == ""


def test_reject_reason_cap_unset_keeps_full_and_env_truncates(monkeypatch):
    from src.domains.runtime import public as rt_public

    token = "rta_8051_reason_cap_" + uuid.uuid4().hex[:8]
    cid, _rid, _name = _mk_credential_raw(token, status="revoked")
    long_reason = "x" * 120
    monkeypatch.delenv("GRAPE_CREDENTIAL_REJECT_REASON_MAX_CHARS", raising=False)
    assert rt_public.record_credential_reject_state(cid, long_reason) is True
    with db_lock:
        c = db.cursor()
        c.execute("SELECT credential_reject_reason FROM runtime_credentials "
                  "WHERE id=?", (cid,))
        assert c.fetchone()[0] == long_reason

    monkeypatch.setenv("GRAPE_CREDENTIAL_REJECT_REASON_MAX_CHARS", "16")
    assert rt_public.record_credential_reject_state(cid, "y" * 80) is True
    with db_lock:
        c = db.cursor()
        c.execute("SELECT credential_reject_reason FROM runtime_credentials "
                  "WHERE id=?", (cid,))
        assert c.fetchone()[0] == "y" * 16


class TestRejectStateVisibility:

    def test_runtime_devices_and_engine_detail_expose_reject_fields(self):
        token = "rta_8051_visible_" + uuid.uuid4().hex[:8]
        cid, rid, _name = _mk_credential_raw(
            token, status="active",
            rejected_at="2026-12-25T01:02:03+00:00", reject_reason="inactive")
        from src.domains.mgmt.routes import settings

        payload = settings.get_runtime_devices(user=USER, page=1, page_size=100)
        dev = next(d for d in payload["devices"] if d.get("credential_id") == cid)
        assert dev["credential_rejected_at"] == "2026-12-25T01:02:03+00:00"
        assert dev["credential_reject_reason"] == "inactive"
        assert "credential_state_reset_at" in dev

        detail = settings.get_agent_runtime_detail(rid, user=USER)
        assert detail["credential_rejected_at"] == "2026-12-25T01:02:03+00:00"
        assert detail["credential_reject_reason"] == "inactive"
        assert "credential_state_reset_at" in detail

    def test_revoked_credential_with_reject_record_stays_visible_for_triage(self):
        token = "rta_8051_triage_" + uuid.uuid4().hex[:8]
        cid, rid, _name = _mk_credential_raw(
            token, status="revoked",
            rejected_at="2026-12-25T01:02:03+00:00", reject_reason="inactive")
        from src.domains.mgmt.routes import settings

        payload = settings.get_runtime_devices(user=USER, page=1, page_size=100)
        assert any(d.get("credential_id") == cid for d in payload["devices"])
        detail = settings.get_agent_runtime_detail(rid, user=USER)
        assert detail["credential_rejected_at"] == "2026-12-25T01:02:03+00:00"
        assert detail["credential_reject_reason"] == "inactive"


class TestAdminResetEndpoint:

    def test_reset_clears_fields_records_timestamp_and_keeps_semantics(self):
        token = "rta_8051_reset_" + uuid.uuid4().hex[:8]
        cid, rid, _name = _mk_credential_raw(
            token, status="active",
            rejected_at="2026-12-19T13:54:18+00:00", reject_reason="inactive")
        from src.domains.mgmt.admin import runtime_credentials_routes as admin_rc

        out = admin_rc.admin_reset_runtime_credential_state(
            cid, admin={"id": 9, "username": "console-admin"})
        assert out["ok"] is True
        assert out["credential_rejected_at"] == ""
        assert out["credential_reject_reason"] == ""
        assert out["credential_state_reset_at"]
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT status, token_hash, credential_rejected_at, "
                "credential_reject_reason, credential_state_reset_at "
                "FROM runtime_credentials WHERE id=?", (cid,))
            status, token_hash, rejected_at, reason, reset_at = c.fetchone()
        assert status == "active", "reset must not change credential status"
        assert token_hash == hashlib.sha256(token.encode()).hexdigest()
        assert rejected_at == "" and reason == ""
        assert reset_at == out["credential_state_reset_at"]

        ctx = rt.CredentialContext(
            id=cid, scope="global", owner_name="", owner_id="", repo_key="")
        who = rt.runtime_whoami(cred=ctx)
        assert who["credential_state_reset_at"] == reset_at
        assert who["credential_rejected_at"] == ""
        assert who["credential_reject_reason"] == ""

        assert agent_mod._credential_reset_supersedes(who)

        from src.domains.runtime.routes.runtime import router

        app = FastAPI()
        app.include_router(router)
        client = TestClient(app)
        resp = client.post(
            "/api/runtime/register",
            json={"device_name": "worker-8051",
                  "runtimes": [{"name": "t8051-eng"}]},
            headers={"Authorization": f"Bearer {token}"})
        assert resp.status_code == 200, resp.text

    def test_reset_unknown_credential_returns_404(self):
        from src.domains.mgmt.admin import runtime_credentials_routes as admin_rc

        with pytest.raises(HTTPException) as ei:
            admin_rc.admin_reset_runtime_credential_state(
                99999999, admin={"id": 9, "username": "console-admin"})
        assert ei.value.status_code == 404

    def test_reset_accepts_credential_uid(self):
        from src.domains.mgmt.admin import runtime_credentials_routes as admin_rc

        token = "rta_8051_uid_" + uuid.uuid4().hex[:8]
        cid, _rid, _name = _mk_credential_raw(
            token, status="active",
            rejected_at="2026-12-25T01:02:03+00:00", reject_reason="inactive")
        cred_uid = str(uuid.uuid4())
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE runtime_credentials SET credential_uid=? WHERE id=?",
                      (cred_uid, cid))
            db.commit()
        out = admin_rc.admin_reset_runtime_credential_state(
            cred_uid, admin={"id": 9, "username": "console-admin"})
        assert out["ok"] is True
        assert out["credential_id"] == cid
        assert out["credential_uid"] == cred_uid
        assert out["credential_state_reset_at"]

    def test_reset_route_requires_admin_auth(self):
        from src.api.deps import require_admin
        from src.domains.mgmt.admin import runtime_credentials_routes as admin_rc

        app = FastAPI()
        app.include_router(admin_rc.router, prefix="/api/admin")
        client = TestClient(app)
        r = client.post("/api/admin/runtime-credentials/1/reset-state")
        assert r.status_code in (401, 403)

        app.dependency_overrides[require_admin] = lambda: {
            "id": 9, "username": "console-admin"}
        client = TestClient(app)
        token = "rta_8051_route_" + uuid.uuid4().hex[:8]
        cid, _rid, _name = _mk_credential_raw(
            token, status="active",
            rejected_at="2026-12-25T01:02:03+00:00", reject_reason="inactive")
        r = client.post(f"/api/admin/runtime-credentials/{cid}/reset-state")
        assert r.status_code == 200, r.text
        assert r.json()["ok"] is True
