import hashlib
import json
import os
import sys
import uuid

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from fastapi.testclient import TestClient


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
            "credential_uid, cred_type, platform) VALUES (?,?,?,?, 'active', ?, 'sandbox', 'cubesandbox')",
            (hashlib.sha256(token.encode()).hexdigest(), f"sbx-{uid[:8]}", uid, "user", "tester"))
        cid = cursor.lastrowid
    return cid


def test_register_insert_branch_writes_cloud_metadata(monkeypatch):
    import src.domains.contracts.sandbox_control as _sc
    monkeypatch.setattr(_sc, "sandbox_provider_ids_by_credential", lambda cid: [2])
    c = _client()
    from src.kernel.session_manager import db, db_lock
    uid = f"repro-guard-{uuid.uuid4().hex[:8]}"
    token = f"rta_{uuid.uuid4().hex}"
    with db_lock:
        d = db.cursor()
        cred_id = _insert_credential(d, db_lock, uid, token)
        db.commit()

    prov_name = f"sbx-{uid[:8]}"
    engine_name = f"opencode:tpl-x:{prov_name}:2"
    ri = json.dumps({"engine_type": "opencode", "platform": "cubesandbox",
                     "provider_id": 2, "provider_name": prov_name,
                     "template_id": "tpl-x", "template_db_id": 6})
    payload = {"device_name": "guard-dev", "cli_version": "cw", "runtimes": [{
        "name": engine_name, "version": "", "healthy": True, "installed": True,
        "cli_path": "", "provider": prov_name, "runtime_type": "cloud",
        "runtime_info": ri, "agent_tags": []}]}
    try:
        r = c.post("/api/runtime/register", json=payload,
                   headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 200, r.text[:200]
        with db_lock:
            d = db.cursor()
            d.execute("SELECT runtime_type, provider, runtime_info, engine_type, provider_id, "
                       "template_id FROM agent_runtimes "
                       "WHERE credential_id=? AND name=?", (cred_id, engine_name))
            row = d.fetchone()
        assert row, "首插引擎行应存在"
        assert row[0] == "cloud", f"runtime_type 应首插即 cloud，实际 {row[0]!r}（空壳回归）"
        assert row[1] == prov_name, f"provider 应为 {prov_name!r}，实际 {row[1]!r}"
        assert json.loads(row[2] or "{}").get("platform") == "cubesandbox", \
            f"runtime_info 应含平台元数据，实际 {row[2][:80]!r}"
        assert row[3] == "opencode", f"engine_type 锚应落库，实际 {row[3]!r}"
        assert row[4] == "2", f"provider_id 锚应落库，实际 {row[4]!r}"
        assert row[5] == "tpl-x", f"template_id 锚应落库，实际 {row[5]!r}"
    finally:
        with db_lock:
            d = db.cursor()
            d.execute("DELETE FROM agent_runtimes WHERE credential_id=?", (cred_id,))
            d.execute("DELETE FROM runtime_credentials WHERE id=?", (cred_id,))
            db.commit()
