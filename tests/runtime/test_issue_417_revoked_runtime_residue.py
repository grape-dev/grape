import os
import sys
import uuid
from datetime import datetime, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

import pytest

from src.kernel.session_manager import db, db_lock


def _now_iso():
    return datetime.now(timezone.utc).isoformat()


def _insert_credential(name: str = "", status: str = "active", scope: str = "global") -> int:
    name = name or f"cred-{uuid.uuid4().hex[:8]}"
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO runtime_credentials (token_hash, name, device_name, scope, owner_name, status, last_seen_at) "
            "VALUES (?, ?, ?, ?, '', ?, ?)",
            (f"hash_{name}", name, f"dev-{name}", scope, status, _now_iso()))
        cid = c.lastrowid
        db.commit()
    return cid


def _insert_runtime(cid: int, name: str = "", last_seen: str = "") -> int:
    name = name or f"engine-{uuid.uuid4().hex[:8]}"
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_runtimes (credential_id, name, status, healthy, scope, last_seen_at) "
            "VALUES (?, ?, 'online', 1, 'global', ?)",
            (cid, name, last_seen or _now_iso()))
        rid = c.lastrowid
        db.commit()
    return rid, name


def _delete_credential_row(cid: int):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM runtime_credentials WHERE id=?", (cid,))
        db.commit()


def _cleanup(cid: int):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_runtimes WHERE credential_id=?", (cid,))
        c.execute("DELETE FROM engine_capabilities WHERE runtime_id IN "
                  "(SELECT id FROM agent_runtimes WHERE credential_id=?)", (cid,))
        c.execute("DELETE FROM runtime_credentials WHERE id=?", (cid,))
        db.commit()


def _overview_runtime_ids():
    from src.domains.insight.routes.dashboard import get_ops_overview
    user = {"id": 1, "username": "tester", "org_id": 0}
    data = get_ops_overview(repo="", user=user)
    return {rt["id"] for rt in data["runtimes"]["list"]}


class _FakeRequest:
    headers = {}
    client = None


class TestRevokedRuntimeResidue:

    def test_orphan_runtime_hidden_after_credential_deleted(self):
        cid = _insert_credential()
        rid, _ = _insert_runtime(cid)
        try:
            assert rid in _overview_runtime_ids()
            _delete_credential_row(cid)
            assert rid not in _overview_runtime_ids(), \
                "凭据已删除的孤儿引擎行不应出现在 runtime 表（查询侧兜底失效）"
        finally:
            _cleanup(cid)

    def test_revoked_status_runtime_hidden(self):
        cid = _insert_credential(status="revoked")
        rid, _ = _insert_runtime(cid)
        try:
            assert rid not in _overview_runtime_ids()
        finally:
            _cleanup(cid)

    def test_active_runtime_still_visible(self):
        cid = _insert_credential()
        rid, _ = _insert_runtime(cid)
        try:
            assert rid in _overview_runtime_ids()
        finally:
            _cleanup(cid)

    def test_null_status_credential_runtime_still_visible(self):
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO runtime_credentials (token_hash, name, device_name, scope, owner_name, last_seen_at) "
                "VALUES (?, ?, ?, 'global', '', ?)",
                (f"hash_null_{uuid.uuid4().hex[:6]}", f"cred-null-{uuid.uuid4().hex[:4]}",
                 f"dev-null-{uuid.uuid4().hex[:4]}", _now_iso()))
            cid = c.lastrowid
            db.commit()
        rid, _ = _insert_runtime(cid)
        try:
            assert rid in _overview_runtime_ids()
        finally:
            _cleanup(cid)


class TestRegisterRaceGuard:

    def test_register_after_revoke_rejected(self):
        from fastapi import HTTPException
        from src.domains.runtime.routes.runtime import runtime_register, RuntimeRegBody

        cid = _insert_credential()
        try:
            body = RuntimeRegBody(device_name="race-dev", runtimes=[{"name": "race-engine"}])
            req = _FakeRequest()
            out = runtime_register(body, req, credential_id=cid)
            assert out["runtimes"]

            with db_lock:
                c2 = db.cursor()
                c2.execute("DELETE FROM agent_runtimes WHERE credential_id=?", (cid,))
                c2.execute("DELETE FROM runtime_credentials WHERE id=?", (cid,))
                db.commit()
            with pytest.raises(HTTPException) as ei:
                runtime_register(body, req, credential_id=cid)
            assert ei.value.status_code == 401

            with db_lock:
                c = db.cursor()
                c.execute("SELECT COUNT(*) FROM agent_runtimes WHERE credential_id=?", (cid,))
                n = c.fetchone()[0]
            assert n == 0, "凭据吊销后 register 不得再写入 agent_runtimes（复活残留行）"
        finally:
            _cleanup(cid)


class TestRevokeCleansEngineCapabilities:

    def test_revoke_deletes_engine_capabilities(self):
        from src.domains.mgmt.routes.settings import revoke_runtime_credential

        cid = _insert_credential()
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE runtime_credentials SET owner_name='tester' WHERE id=?", (cid,))
            db.commit()
        rid, _ = _insert_runtime(cid)
        with db_lock:
            c = db.cursor()
            c.execute("INSERT INTO engine_capabilities (runtime_id, tag, enabled) VALUES (?, 'coding', 1)", (rid,))
            db.commit()
        try:
            revoke_runtime_credential(cid, {"id": 1, "username": "tester", "auth_type": "api_key"})
            with db_lock:
                c = db.cursor()
                c.execute("SELECT COUNT(*) FROM engine_capabilities WHERE runtime_id=?", (rid,))
                assert c.fetchone()[0] == 0, "revoke 应级联删除 engine_capabilities"
                c.execute("SELECT COUNT(*) FROM agent_runtimes WHERE credential_id=?", (cid,))
                assert c.fetchone()[0] == 0
        finally:
            _cleanup(cid)
