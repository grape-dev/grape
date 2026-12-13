"""Issue #6562 端到端：真 HTTP 注册 → 落库 → HTTP claim 被闸门拦/放。

与 test_issue_6562_gate_integration 的区别：这里走 FastAPI 路由与 Bearer 鉴权，
断言的是 worker 实际会看到的行为（claim 返回 task=null，而不是 500）。
"""
from __future__ import annotations

import hashlib
import json
import secrets
import time
import uuid

import pytest

from fastapi.testclient import TestClient

import src.domains.runtime.engine.service as svc
from src.kernel.session_manager import db, db_lock

HIGH_ID_BASE = 7_400_000


def _schema_ready() -> bool:
    needed = {"agent_runtimes", "runtime_credentials", "audit_logs",
              "managed_repos", "agent_tasks"}
    with db_lock:
        rows = db.cursor().execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name IN (?,?,?,?,?)",
            tuple(sorted(needed))).fetchall()
    return {r[0] for r in rows} == needed


@pytest.fixture()
def env(monkeypatch):
    if not _schema_ready():
        pytest.fail("共享 session DB 被其它用例重建/缺表；安全 HTTP 回归不允许 skip")
    monkeypatch.setattr(svc, "_env_vis_columns_missing", False, raising=False)

    cid, token = 0, ""
    for _ in range(20):
        cid = HIGH_ID_BASE + int(uuid.uuid4().int % 500_000)
        token = "rta_" + secrets.token_urlsafe(32)
        with db_lock:
            try:
                db.cursor().execute(
                    "INSERT INTO runtime_credentials "
                    "(id, token_hash, name, device_name, scope, owner_name, status, last_seen_at) "
                    "VALUES (?,?,?,?, 'global', '', 'active', ?)",
                    (cid, hashlib.sha256(token.encode()).hexdigest(),
                     f"cred-6562http-{cid}", f"dev-6562http-{cid}",
                     time.strftime("%Y-%m-%dT%H:%M:%S+00:00")))
                db.commit()
                break
            except Exception:
                db.rollback()
    else:
        pytest.fail("无法分配测试凭据 id；HTTP 回归不允许 skip")

    name = f"dsh-6562h-{uuid.uuid4().hex[:6]}"
    tid = f"t_6562http_{uuid.uuid4().hex[:8]}"
    client = TestClient(__import__("src.api.main", fromlist=["app"]).app)
    try:
        yield cid, token, name, tid, client
    finally:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM agent_tasks WHERE id=?", (tid,))
            c.execute("DELETE FROM agent_runtimes WHERE credential_id=?", (cid,))
            c.execute("DELETE FROM runtime_credentials WHERE id=?", (cid,))
            db.commit()


def _register(client, token, cid, name, verdict, at=None):
    ev = {"backend": "dsh", "verdict": verdict, "channel": "GRAPE_AUTH_FILE",
          "channel_ok": verdict == "ok", "ready": verdict == "ok"}
    if at is not None:
        ev["at"] = at
    r = client.post("/api/runtime/register", headers={"Authorization": f"Bearer {token}"},
                    json={"device_name": f"dev-6562http-{uuid.uuid4().hex[:6]}",
                          "runtimes": [{"name": name, "version": "w-test",
                                        "healthy": True, "installed": True,
                                        "env_visibility": ev}]})
    assert r.status_code == 200, r.text
    with db_lock:
        row = db.cursor().execute(
            "SELECT id, env_probe_verdict, env_visibility FROM agent_runtimes "
            "WHERE credential_id=? ORDER BY id DESC LIMIT 1", (cid,)).fetchone()
    assert row, "注册后没有 runtime 行"
    return row


def _claim(client, token, rid):
    r = client.post(f"/api/runtime/runtimes/{rid}/tasks/claim",
                    headers={"Authorization": f"Bearer {token}"}, json={})
    assert r.status_code == 200, r.text
    return r.json().get("task")


def _enqueue_bound(rid: int, tid: str):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, status, prompt, repo_key, issue_id, agent_type) "
            "VALUES (?,?,?,?, 'queued', 'p', 'gitcode:owner/repo', '#6562', 'issue')",
            (tid, f"sess-{uuid.uuid4().hex[:8]}", rid, 1))
        db.commit()


def test_http_register_fail_blocks_claim_then_ok_allows(env):
    cid, token, name, tid, client = env
    rid, verdict, ev_json = _register(client, token, cid, name, "fail", at=time.time())
    assert verdict == "fail"
    assert json.loads(ev_json)["verdict"] == "fail"

    _enqueue_bound(rid, tid)
    assert svc.claim(rid) is None, "前置已登记 fail，认领必须先被拦"
    assert _claim(client, token, rid) is None, "HTTP claim 也必须返回 task=null"

    # 定向认领（bound）不受闸门影响，避免交棒链干等；它会把 task1 领走
    r = client.post(f"/api/runtime/runtimes/{rid}/tasks/claim-bound",
                    headers={"Authorization": f"Bearer {token}"},
                    json={"expected_task_id": tid, "expected_event_seq": 1})
    assert r.status_code == 200, r.text
    assert (r.json().get("task") or {}).get("id") == tid, "定向认领不应被闸门拦"

    # 再报 ok → 立即解除，广播认领可拿到新任务
    _register(client, token, cid, name, "ok", at=time.time())
    tid2 = tid + "_b"
    _enqueue_bound(rid, tid2)
    got = _claim(client, token, rid)
    assert got and got.get("id") == tid2, "ok 之后 HTTP claim 必须拿到任务"
    with db_lock:
        db.cursor().execute("DELETE FROM agent_tasks WHERE id=?", (tid2,))
        db.commit()