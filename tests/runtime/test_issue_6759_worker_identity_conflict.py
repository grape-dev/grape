"""Issue #6759: same-credential Worker instances must be visible and diagnosed.

Two Workers started with the same runtime credential register one stable identity
(credential + engine uid) and overwrite each other's device name and engine row. The
register path now records each Worker process as a leased instance and returns a
conflict diagnosis naming the instances and the working directories involved.

These cases drive the real HTTP register/heartbeat path, so the lease bookkeeping and
the conflict reply are proven through the route a Worker actually calls.
"""
import hashlib
import os
import sys
import uuid

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from fastapi.testclient import TestClient  # noqa: E402

from src.kernel.session_manager import db, db_lock  # noqa: E402


def _client():
    os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")
    from src.api.grape_worker_server import app
    return TestClient(app)


def _credential(name: str) -> tuple[int, str]:
    token = f"rta_{uuid.uuid4().hex}"
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO runtime_credentials (token_hash, name, scope, status) "
                  "VALUES (?,?, 'global', 'active')",
                  (hashlib.sha256(token.encode()).hexdigest(), name))
        cid = c.lastrowid
        db.commit()
    return cid, token


def _register(client, token, *, device, instance_id, workdir, host="test-host"):
    payload = {
        "device_name": device,
        "cli_version": "test",
        "instance_id": instance_id,
        "host_name": host,
        "workdir": workdir,
        "pid": 1000,
        "runtimes": [{"name": "opencode", "version": "v1", "healthy": True}],
    }
    return client.post("/api/runtime/register", json=payload,
                       headers={"Authorization": f"Bearer {token}"})


def _cred_uid(cid: int) -> str:
    with db_lock:
        row = db.cursor().execute(
            "SELECT credential_uid FROM runtime_credentials WHERE id=?", (cid,)).fetchone()
    return (row[0] if row else "") or ""


def _cleanup(cid: int):
    cuid = _cred_uid(cid)
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_runtimes WHERE credential_id=?", (cid,))
        c.execute("DELETE FROM grape_t_worker_instances WHERE credential_uid=?", (cuid,))
        c.execute("DELETE FROM runtime_credentials WHERE id=?", (cid,))
        db.commit()


def _device_name(cid: int) -> str:
    with db_lock:
        row = db.cursor().execute(
            "SELECT device_name FROM runtime_credentials WHERE id=?", (cid,)).fetchone()
    return (row[0] if row else "") or ""


def _instance_rows(cid: int):
    cuid = _cred_uid(cid)
    with db_lock:
        return db.cursor().execute(
            "SELECT instance_key, device_name, workdir, lease_expires_at "
            "FROM grape_t_worker_instances WHERE credential_uid=? ORDER BY first_seen_at",
            (cuid,)).fetchall()


def test_second_instance_reports_conflict_and_keeps_first_device_name():
    client = _client()
    cid, token = _credential(f"conflict-{uuid.uuid4().hex[:8]}")
    try:
        first = _register(client, token, device="worker-a", instance_id="inst-a",
                          workdir="/srv/worker-a")
        assert first.status_code == 200, first.text
        assert "instance_conflicts" not in first.json()

        second = _register(client, token, device="worker-b", instance_id="inst-b",
                           workdir="/srv/worker-b")
        assert second.status_code == 200, second.text
        conflicts = second.json().get("instance_conflicts") or []
        assert len(conflicts) == 1, second.json()
        message = conflicts[0]["message"]
        assert "worker-a" in message and "worker-b" in message
        assert "/srv/worker-a" in message and "/srv/worker-b" in message
        assert "停用重复实例" in message and "配置独立凭据" in message
        # 后注册实例不得静默覆盖既有设备名（执行环境标识保持稳定）。
        assert _device_name(cid) == "worker-a"
        assert len(_instance_rows(cid)) == 2
    finally:
        _cleanup(cid)


def test_register_is_idempotent_per_instance_and_conflict_is_stable():
    client = _client()
    cid, token = _credential(f"conflict-idem-{uuid.uuid4().hex[:8]}")
    try:
        first = _register(client, token, device="worker-a", instance_id="inst-a",
                          workdir="/srv/worker-a")
        assert first.status_code == 200
        rid = first.json()["runtimes"][0]["id"]
        _register(client, token, device="worker-b", instance_id="inst-b",
                  workdir="/srv/worker-b")

        again = _register(client, token, device="worker-a", instance_id="inst-a",
                          workdir="/srv/worker-a")
        assert again.status_code == 200
        assert again.json()["runtimes"][0]["id"] == rid
        assert len(_instance_rows(cid)) == 2
        assert _device_name(cid) == "worker-a"
    finally:
        _cleanup(cid)


def test_heartbeat_renews_instance_lease():
    client = _client()
    cid, token = _credential(f"conflict-hb-{uuid.uuid4().hex[:8]}")
    try:
        _register(client, token, device="worker-a", instance_id="inst-a",
                  workdir="/srv/worker-a")
        cuid = _cred_uid(cid)
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE grape_t_worker_instances SET lease_expires_at=0 "
                      "WHERE credential_uid=?", (cuid,))
            db.commit()
        r = client.post("/api/runtime/heartbeat", json={
            "runtime_ids": [], "instance_id": "inst-a",
            "host_name": "test-host", "workdir": "/srv/worker-a", "pid": 1000,
        }, headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 200, r.text
        lease = _instance_rows(cid)[0][3]
        assert lease > 0
    finally:
        _cleanup(cid)


def test_platform_query_lists_active_instances_for_credential():
    from src.api.deps import require_no_session_token
    from src.api.main import app

    cid, token = _credential(f"conflict-list-{uuid.uuid4().hex[:8]}")
    try:
        worker = _client()
        _register(worker, token, device="worker-a", instance_id="inst-a",
                  workdir="/srv/worker-a")
        _register(worker, token, device="worker-b", instance_id="inst-b",
                  workdir="/srv/worker-b")
        app.dependency_overrides[require_no_session_token] = lambda: {
            "id": "admin-6759", "token_type": "admin"}
        try:
            r = TestClient(app).get(f"/api/runtime/credentials/{cid}/worker-instances")
        finally:
            app.dependency_overrides.pop(require_no_session_token, None)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["count"] == 2, body
        assert {i["device_name"] for i in body["active_instances"]} == {
            "worker-a", "worker-b"}, body
    finally:
        _cleanup(cid)


def test_platform_query_rejects_invisible_credential():
    from src.api.deps import require_no_session_token
    from src.api.main import app

    cid, _token = _credential(f"conflict-deny-{uuid.uuid4().hex[:8]}")
    try:
        app.dependency_overrides[require_no_session_token] = lambda: {
            "id": "plain-6759", "username": "plain-6759", "token_type": "user"}
        try:
            r = TestClient(app).get(f"/api/runtime/credentials/{cid}/worker-instances")
        finally:
            app.dependency_overrides.pop(require_no_session_token, None)
        assert r.status_code == 403, r.text
    finally:
        _cleanup(cid)


def test_platform_query_missing_credential_is_404():
    from src.api.deps import require_no_session_token
    from src.api.main import app

    app.dependency_overrides[require_no_session_token] = lambda: {
        "id": "admin-6759", "token_type": "admin"}
    try:
        r = TestClient(app).get("/api/runtime/credentials/999999999/worker-instances")
    finally:
        app.dependency_overrides.pop(require_no_session_token, None)
    assert r.status_code == 404, r.text


def test_platform_query_never_registered_credential_counts_zero():
    from src.api.deps import require_no_session_token
    from src.api.main import app

    cid, _token = _credential(f"conflict-empty-{uuid.uuid4().hex[:8]}")
    try:
        assert _cred_uid(cid) == ""
        app.dependency_overrides[require_no_session_token] = lambda: {
            "id": "admin-6759", "token_type": "admin"}
        try:
            r = TestClient(app).get(f"/api/runtime/credentials/{cid}/worker-instances")
        finally:
            app.dependency_overrides.pop(require_no_session_token, None)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["count"] == 0 and body["active_instances"] == [], body
    finally:
        _cleanup(cid)


def test_expired_instance_does_not_count_as_conflict():
    client = _client()
    cid, token = _credential(f"conflict-exp-{uuid.uuid4().hex[:8]}")
    try:
        _register(client, token, device="worker-a", instance_id="inst-a",
                  workdir="/srv/worker-a")
        cuid = _cred_uid(cid)
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE grape_t_worker_instances SET lease_expires_at=0 "
                      "WHERE credential_uid=?", (cuid,))
            db.commit()
        r = _register(client, token, device="worker-c", instance_id="inst-c",
                      workdir="/srv/worker-c")
        assert r.status_code == 200
        assert "instance_conflicts" not in r.json()
        assert len(_instance_rows(cid)) == 1
        assert _device_name(cid) == "worker-c"
    finally:
        _cleanup(cid)
