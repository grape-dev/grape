"""Issue #4515：worker 注册上报的 max_concurrent 落库，人工设置不被覆盖。"""
import hashlib
import os
import sys
import uuid

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from fastapi.testclient import TestClient  # noqa: E402


def _client():
    os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")
    from src.api.grape_worker_server import app
    return TestClient(app)


def _insert_credential(cursor, lock, uid, token):
    with lock:
        cursor.execute("DELETE FROM agent_runtimes WHERE credential_id IN "
                       "(SELECT id FROM runtime_credentials WHERE credential_uid=?)", (uid,))
        cursor.execute("DELETE FROM runtime_credentials WHERE credential_uid=?", (uid,))
        cursor.execute(
            "INSERT INTO runtime_credentials (token_hash, name, scope, owner_name, status, "
            "credential_uid, cred_type) VALUES (?,?,?,?, 'active', ?, 'local')",
            (hashlib.sha256(token.encode()).hexdigest(), f"local-{uid[:8]}", "user", "tester", uid))
        cid = cursor.lastrowid
    return cid


def _register(client, token, engine_name, max_concurrent):
    payload = {"device_name": "mc-dev", "cli_version": "1.0", "runtimes": [{
        "name": engine_name, "version": "1.0", "healthy": True, "installed": True,
        "cli_path": "/usr/bin/opencode", "runtime_type": "local",
        "max_concurrent": max_concurrent}]}
    r = client.post("/api/runtime/register", json=payload,
                    headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200, r.text[:300]


def test_reported_max_concurrent_persisted_and_manual_wins():
    c = _client()
    from src.kernel.session_manager import db, db_lock
    uid = f"mc-guard-{uuid.uuid4().hex[:8]}"
    token = f"rta_{uuid.uuid4().hex}"
    engine_name = f"testengine:{uid[:8]}"
    with db_lock:
        d = db.cursor()
        cred_id = _insert_credential(d, db_lock, uid, token)
        db.commit()

    def _read():
        with db_lock:
            d = db.cursor()
            d.execute("SELECT max_concurrent FROM agent_runtimes "
                      "WHERE credential_id=? AND name=?", (cred_id, engine_name))
            row = d.fetchone()
        assert row, "注册后引擎行应存在"
        return row[0]

    try:
        _register(c, token, engine_name, 4)
        assert _read() == 4, "worker 上报并发应落库"

        with db_lock:
            d = db.cursor()
            d.execute("UPDATE agent_runtimes SET max_concurrent_source='manual' "
                      "WHERE credential_id=? AND name=?", (cred_id, engine_name))
            db.commit()

        _register(c, token, engine_name, 8)
        assert _read() == 4, "人工设置的并发不被后续注册覆盖"
    finally:
        with db_lock:
            d = db.cursor()
            d.execute("DELETE FROM agent_runtimes WHERE credential_id=?", (cred_id,))
            d.execute("DELETE FROM runtime_credentials WHERE id=?", (cred_id,))
            db.commit()