"""Issue #4515：worker 注册上报的 max_concurrent 落库，人工设置与云引擎容量不被覆盖。"""
import hashlib
import os
import sys
import uuid

import pytest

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


def _register(client, token, engine_name, max_concurrent, runtime_type="local"):
    payload = {"device_name": "mc-dev", "cli_version": "1.0", "runtimes": [{
        "name": engine_name, "version": "1.0", "healthy": True, "installed": True,
        "cli_path": "/usr/bin/opencode", "runtime_type": runtime_type,
        "max_concurrent": max_concurrent}]}
    r = client.post("/api/runtime/register", json=payload,
                    headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200, r.text[:300]


class _Engine:
    """一条凭据下的单个引擎行：注册、读回落库值、改行、清理。"""

    def __init__(self):
        from src.kernel.session_manager import db, db_lock
        self.db = db
        self.lock = db_lock
        self.client = _client()
        self.uid = f"mc-guard-{uuid.uuid4().hex[:8]}"
        self.token = f"rta_{uuid.uuid4().hex}"
        self.name = f"testengine:{self.uid[:8]}"
        with db_lock:
            self.cred_id = _insert_credential(db.cursor(), db_lock, self.uid, self.token)
            db.commit()

    def register(self, max_concurrent, runtime_type="local"):
        _register(self.client, self.token, self.name, max_concurrent, runtime_type)

    def read(self):
        with self.lock:
            d = self.db.cursor()
            d.execute("SELECT max_concurrent FROM agent_runtimes "
                      "WHERE credential_id=? AND name=?", (self.cred_id, self.name))
            row = d.fetchone()
        assert row, "注册后引擎行应存在"
        return row[0]

    def update_row(self, assignments):
        with self.lock:
            self.db.cursor().execute(
                f"UPDATE agent_runtimes SET {assignments} WHERE credential_id=? AND name=?",
                (self.cred_id, self.name))
            self.db.commit()

    def cleanup(self):
        with self.lock:
            d = self.db.cursor()
            d.execute("DELETE FROM agent_runtimes WHERE credential_id=?", (self.cred_id,))
            d.execute("DELETE FROM runtime_credentials WHERE id=?", (self.cred_id,))
            self.db.commit()


@pytest.fixture
def engine():
    e = _Engine()
    yield e
    e.cleanup()


def test_reported_max_concurrent_persisted_and_manual_wins(engine):
    engine.register(4)
    assert engine.read() == 4, "worker 上报并发应落库"

    engine.update_row("max_concurrent_source='manual'")
    engine.register(8)
    assert engine.read() == 4, "人工设置的并发不被后续注册覆盖"


def test_cloud_engine_keeps_provider_derived_value(engine):
    """云引擎并发由 provider 容量派生，本机内存推导值不得改写。"""
    engine.register(4, runtime_type="cloud")
    assert engine.read() != 4, "云引擎并发被 worker 上报值改写"


def test_engine_already_carrying_provider_is_not_rewritten(engine):
    """降级注册（不带 runtime_type/provider）不改写 provider 托管行的容量。"""
    engine.register(4, runtime_type="cloud")
    before = engine.read()
    assert before != 4
    engine.register(8)
    assert engine.read() == before, "provider 托管容量被本机推导值改写"