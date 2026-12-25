import json
import uuid

import base64 as _b64
import os as _os
_os.environ.setdefault("GRAPE_DB_ENCRYPTION_KEY",
                       _b64.urlsafe_b64encode(bytes(range(32))).decode())

import pytest
from fastapi.testclient import TestClient

from src.api.grape_server import app as _mgmt_app
from src.kernel.auth_sdk.jwt_utils import create_access_token
from src.kernel.session_manager import db, db_lock

client = TestClient(_mgmt_app)


@pytest.fixture(autouse=True)
def _devbox_route_env(monkeypatch):
    from src.domains.mgmt.routes import devbox as dv
    monkeypatch.setattr(dv, "_relay_base", lambda: "https://relay.example.com")
    monkeypatch.setattr(dv, "_get_ak_sk", lambda user: ("AKTEST", "SKTEST"))
    monkeypatch.setattr(dv, "_existing_auto_credential", lambda owner: False)
    monkeypatch.setattr(dv, "_relay_delete_key", lambda ak, sk, key_id: True)
    from src.domains.mgmt.routes import install as _ir
    monkeypatch.setattr(_ir, "install_pool_available", lambda: False)
    yield


def _jwt(user):
    return {"Authorization": f"Bearer {create_access_token(user['id'], user['username'], 0)}"}


def _make_user():
    from src.domains.mgmt.auth import grape_account_db
    return grape_account_db.create_grape_account(
        f"dbxroute_{uuid.uuid4().hex[:8]}", email=None, password="pw")


def _body(name):
    return {"name": name, "scope": "user"}


def _cleanup(cred_id, name):
    with db_lock:
        c = db.cursor()
        c.execute("SELECT id FROM grape_t_sandbox_provider_config "
                  "WHERE runtime_credential_id=?", (cred_id,))
        pids = [r[0] for r in (c.fetchall() or [])]
        for pid in pids:
            c.execute("DELETE FROM grape_t_sandbox_worker_jobs WHERE provider_id=?", (pid,))
            c.execute("DELETE FROM grape_t_sandbox_provider_workers WHERE provider_id=?", (pid,))
            c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE id=?", (pid,))
        c.execute("DELETE FROM runtime_credentials WHERE name=?", (name,))
        db.commit()


def _provider_row(cred_id):
    with db_lock:
        c = db.cursor()
        c.execute("SELECT id, validation_status, validation_error, enabled, max_sandboxes "
                  "FROM grape_t_sandbox_provider_config "
                  "WHERE runtime_credential_id=?", (cred_id,))
        return c.fetchone()


def _provider_extra(cred_id):
    with db_lock:
        c = db.cursor()
        c.execute("SELECT extra_config FROM grape_t_sandbox_provider_config "
                  "WHERE runtime_credential_id=?", (cred_id,))
        row = c.fetchone()
    raw = row[0] if row else None
    return (json.loads(raw) if isinstance(raw, str) else (raw or {})) if row else None


def _validate_job(provider_id):
    with db_lock:
        c = db.cursor()
        c.execute("SELECT id, status, job_type, payload_json FROM grape_t_sandbox_worker_jobs "
                  "WHERE provider_id=? AND job_type='validate_cred' "
                  "ORDER BY created_at DESC LIMIT 1", (provider_id,))
        return c.fetchone()


def test_post_202_pending_enqueues_validate_job_without_platform_call(monkeypatch):
    from src.domains.mgmt.routes import devbox as dv
    monkeypatch.setattr(dv, "_relay_request",
                        lambda m, p, ak, sk, body=None: {"api_key": "dbx-key-1", "id": "rk-1"})
    from src.domains.runtime.agents.sandbox.backends import devbox as _dbx_backend

    class _BoomAdapter:
        def __init__(self, *a, **k):
            raise AssertionError("control plane must not instantiate DevBoxAdapter")

        def list_templates(self, cfg):
            raise AssertionError("control plane must not call list_templates")

    monkeypatch.setattr(_dbx_backend, "DevBoxAdapter", _BoomAdapter)
    user = _make_user()
    name = f"dbx-route-{uuid.uuid4().hex[:6]}"
    resp = client.post("/api/devbox/credentials", json=_body(name), headers=_jwt(user))
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert str(data["token"]).startswith("rta_")
    assert data["relay_key_name"].startswith("grape-devbox-")
    assert data["validation_status"] == "pending"
    assert data["validation"]["queued"] is True
    assert data["validation_job_id"]
    assert data["templates_detected"] == 0, "A14：字段保留但类型保持 int，固定 0"
    assert data["job_id"] == data["validation_job_id"] and data["job_id"]
    assert data["status"] in ("queued", "running", "valid", "invalid", "pending")
    assert data["install"]["queued"] is False
    extra = _provider_extra(data["id"])
    assert extra and extra.get("relay_key_id") == "rk-1"
    row = _provider_row(data["id"])
    assert row is not None
    pid, vstatus, verr, enabled, _max = row
    assert vstatus == "pending" and verr == ""
    assert int(enabled) == 1
    job = _validate_job(pid)
    assert job and job[1] == "queued" and job[2] == "validate_cred"
    payload = json.loads(job[3] or "{}")
    assert payload.get("provider_id") == pid
    assert int(payload.get("credential_id") or 0) == int(data["id"])
    assert "api_key" not in json.dumps(payload).lower()
    _cleanup(data["id"], name)


def test_post_409_already_valid_gate_zero_external_calls(monkeypatch):
    from src.domains.mgmt.routes import devbox as dv
    monkeypatch.setattr(dv, "_existing_auto_credential", lambda owner: True)
    monkeypatch.setattr(dv, "_existing_auto_credential_info", lambda owner: (9006, "rk-9"))
    monkeypatch.setattr(dv, "_validation_status_for_credential", lambda cid: "valid")
    calls = []
    monkeypatch.setattr(dv, "_relay_request",
                        lambda *a, **k: calls.append(a) or {})
    user = _make_user()
    resp = client.post("/api/devbox/credentials", json=_body("dup"), headers=_jwt(user))
    assert resp.status_code == 409
    assert resp.json()["detail"]["reason"] == "already_valid"
    assert calls == []


def test_post_rollback_deletes_relay_key_on_credential_write_failure(monkeypatch):
    from src.domains.mgmt.routes import devbox as dv
    from fastapi import HTTPException
    monkeypatch.setattr(dv, "_relay_request",
                        lambda m, p, ak, sk, body=None: {"api_key": "dbx-key-2", "id": "rk-2"})
    deleted = []
    monkeypatch.setattr(dv, "_relay_delete_key",
                        lambda ak, sk, key_id: deleted.append(key_id) or True)

    def _fail(*a, **k):
        raise HTTPException(status_code=409, detail={"code": 409, "message": "conflict"})

    monkeypatch.setattr("src.domains.mgmt.routes.settings.create_runtime_credential", _fail)
    user = _make_user()
    name = f"dbx-rb-{uuid.uuid4().hex[:6]}"
    resp = client.post("/api/devbox/credentials", json=_body(name), headers=_jwt(user))
    assert resp.status_code == 409
    assert deleted == ["rk-2"]
    with db_lock:
        c = db.cursor()
        c.execute("SELECT COUNT(*) FROM runtime_credentials WHERE name=?", (name,))
        assert c.fetchone()[0] == 0


def test_post_502_when_mint_response_missing_key(monkeypatch):
    from src.domains.mgmt.routes import devbox as dv
    monkeypatch.setattr(dv, "_relay_request", lambda m, p, ak, sk, body=None: {})
    user = _make_user()
    name = f"dbx-bad-{uuid.uuid4().hex[:6]}"
    resp = client.post("/api/devbox/credentials", json=_body(name), headers=_jwt(user))
    assert resp.status_code == 502
    with db_lock:
        c = db.cursor()
        c.execute("SELECT COUNT(*) FROM runtime_credentials WHERE name=?", (name,))
        assert c.fetchone()[0] == 0


def test_post_404_when_relay_not_configured(monkeypatch):
    from fastapi import HTTPException
    from src.domains.mgmt.routes import devbox as dv
    monkeypatch.setattr(dv, "_relay_base",
                        lambda: (_ for _ in ()).throw(HTTPException(status_code=404)))
    user = _make_user()
    resp = client.post("/api/devbox/credentials", json=_body("x"), headers=_jwt(user))
    assert resp.status_code == 404


def test_post_max_sandboxes_lands_in_provider_row(monkeypatch):
    from src.domains.mgmt.routes import devbox as dv
    monkeypatch.setattr(dv, "_relay_request",
                        lambda m, p, ak, sk, body=None: {"api_key": "dbx-key-3", "id": "rk-3"})
    from src.domains.mgmt.routes import install as _ir
    monkeypatch.setattr(_ir, "install_pool_available", lambda: False)

    def _ms(cred_id):
        with db_lock:
            c = db.cursor()
            c.execute("SELECT max_sandboxes FROM grape_t_sandbox_provider_config "
                      "WHERE runtime_credential_id=?", (cred_id,))
            row = c.fetchone()
        return row[0] if row else None

    for sent, expect in [(5, 5), (99, 10), (0, 10), (None, 10)]:
        user = _make_user()
        name = f"dbx-ms-{uuid.uuid4().hex[:6]}"
        body = {"name": name, "scope": "user"}
        if sent is not None:
            body["max_sandboxes"] = sent
        resp = client.post("/api/devbox/credentials", json=body, headers=_jwt(user))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert _ms(data["id"]) == expect, f"sent={sent} expect={expect}"
        _cleanup(data["id"], name)


def test_status_endpoint_exposes_pending_validation(monkeypatch):
    from src.domains.mgmt.routes import devbox as dv
    monkeypatch.setattr(dv, "_relay_request",
                        lambda m, p, ak, sk, body=None: {"api_key": "dbx-key-4", "id": "rk-4"})
    user = _make_user()
    name = f"dbx-st-{uuid.uuid4().hex[:6]}"
    resp = client.post("/api/devbox/credentials", json=_body(name), headers=_jwt(user))
    assert resp.status_code == 200
    monkeypatch.setattr(dv, "_existing_auto_credential_info",
                        lambda owner: (int(resp.json()["id"]), "grape-devbox-x"))
    st = client.get("/api/devbox/credentials/status", headers=_jwt(user))
    assert st.status_code == 200, st.text
    cred = st.json()["credential"]
    assert cred["validation_status"] == "pending"
    assert cred["validation_effective_state"] == "blocked_pending_validation"
    _cleanup(resp.json()["id"], name)

def test_revalidate_invalid_reclaims_then_remints(monkeypatch):
    from src.domains.mgmt.routes import devbox as dv
    from src.domains.mgmt import provider_validation as pv
    calls = []
    mint = {"key": "dbx-key-old", "id": "rk-old"}

    def _request(m, p, ak, sk, body=None):
        calls.append(("mint", body))
        return {"api_key": mint["key"], "id": mint["id"]}

    monkeypatch.setattr(dv, "_relay_request", _request)
    deleted = []
    monkeypatch.setattr(dv, "_relay_delete_key",
                        lambda ak, sk, key_id: deleted.append(key_id) or True)
    user = _make_user()
    name = f"dbx-rv-{uuid.uuid4().hex[:6]}"
    resp = client.post("/api/devbox/credentials", json=_body(name), headers=_jwt(user))
    assert resp.status_code == 200
    old_cid = int(resp.json()["id"])
    pid = _provider_row(old_cid)[0]
    pv.apply_result(pid, ok=False, error="401", source="test")
    assert _provider_row(old_cid)[1] == "invalid"
    mint.update({"key": "dbx-key-new", "id": "rk-new"})
    calls.clear()
    monkeypatch.setattr(dv, "_existing_auto_credential_info",
                        lambda owner: (old_cid, "grape-devbox-x"))
    rv = client.post("/api/devbox/credentials/revalidate", headers=_jwt(user))
    assert rv.status_code == 200, rv.text
    body = rv.json()
    assert body["reissued"] is True and body["source"] == "ak_sk_exchange"
    assert body["validation_status"] == "pending" and body["validation_job_id"]
    assert deleted == ["rk-old"], "旧 Key 必须先回收且只回收一次"
    assert [c[0] for c in calls] == ["mint"], "回收后只 mint 一次"
    assert int(body["id"]) != old_cid
    assert _provider_row(int(body["id"]))[1] == "pending"
    _cleanup(old_cid, name)
    _cleanup(int(body["id"]), "")


def test_revalidate_without_credential_asks_aksk_when_missing(monkeypatch):
    from src.domains.mgmt.routes import devbox as dv
    monkeypatch.setattr(dv, "_existing_auto_credential_info", lambda owner: (None, ""))
    monkeypatch.setattr(dv, "_ak_sk_or_empty", lambda user: ("", ""))
    user = _make_user()
    resp = client.post("/api/devbox/credentials/revalidate", headers=_jwt(user))
    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"]["reason"] == "aksk_missing"
    assert "General Settings" in resp.json()["detail"]["message"]
    assert "API key" not in resp.json()["detail"]["message"]

def test_openapi_contract_200_job_id_and_deprecated_templates():
    from src.api.grape_server import app

    spec = app.openapi()
    op = spec["paths"]["/api/devbox/credentials"]["post"]
    assert "200" in op["responses"], "建凭据必须保持已发布的 200"
    assert "202" not in op["responses"], "不得把 200 改成 202（契约 break）"
    schema = op["responses"]["200"]["content"]["application/json"]["schema"]
    ref = schema.get("$ref")
    if ref:
        schema = spec["components"]["schemas"][ref.rsplit("/", 1)[-1]]
    props = schema["properties"]
    assert {"job_id", "status"} <= set(props), "200 响应需声明 additive job_id/status"
    field = props["templates_detected"]
    assert field.get("deprecated") is True, "templates_detected 必须标 deprecated"
    assert "2.4.0" in (field.get("description") or ""), "弃用说明需给出评估版本"
