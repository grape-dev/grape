import json
import sqlite3
import threading
from datetime import datetime, timezone

import pytest
from fastapi import HTTPException

import src.domains.runtime.routes.runtime as rt
import src.api.db_setup as db_setup_mod
import src.domains.runtime.engine.service as service_mod
import src.domains.mgmt.user.db as user_db_mod
from src.api.db_setup import init_database

UID_A = "aaaa1111-1111-5111-8111-111111111111"


@pytest.fixture()
def env(tmp_path, monkeypatch):
    import src.session_manager as sm

    db_path = str(tmp_path / "integration.db")
    monkeypatch.setenv("DEVOPS_DB_BACKEND", "sqlite")
    for _k in ("DEVOPS_DB_HOST", "DEVOPS_DB_PORT", "DEVOPS_DB_USER", "DEVOPS_DB_PASSWORD", "DEVOPS_DB_NAME"):
        monkeypatch.delenv(_k, raising=False)
    monkeypatch.setenv("DEVOPS_DB_PATH", db_path)
    conn = sqlite3.connect(db_path, check_same_thread=False)
    lock = threading.RLock()
    monkeypatch.setattr(sm, "db", conn, raising=True)
    monkeypatch.setattr(sm, "db_lock", lock, raising=True)
    monkeypatch.setattr(db_setup_mod, "db", conn, raising=True)
    monkeypatch.setattr(db_setup_mod, "db_lock", lock, raising=True)
    monkeypatch.setattr(service_mod, "db", conn, raising=True)
    monkeypatch.setattr(service_mod, "db_lock", lock, raising=True)
    monkeypatch.setattr(rt, "db", conn, raising=True)
    monkeypatch.setattr(rt, "db_lock", lock, raising=True)
    monkeypatch.setattr(user_db_mod, "db", conn, raising=True)
    monkeypatch.setattr(user_db_mod, "db_lock", lock, raising=True)
    init_database()
    yield conn
    conn.close()


def _seed_engine(conn, credential_id=1, name="engine-a", uid=UID_A, tag="all"):
    conn.execute(
        "INSERT INTO runtime_credentials (id, token_hash, name, device_name, scope, status) "
        "VALUES (?, 'x', 'cred', 'dev', 'global', 'active')", (credential_id,))
    conn.execute(
        "INSERT INTO agent_runtimes (id, credential_id, name, engine_uid, status, healthy, "
        "max_concurrent, agent_tags, last_seen_at, probe_status, worker_version) "
        "VALUES (?, ?, ?, ?, 'online', 1, 20, ?, ?, 'ok', 'v-test')",
        (2, credential_id, name, uid, json.dumps([tag]),
         datetime.now(timezone.utc).isoformat()))
    conn.execute(
        "INSERT INTO engine_capabilities (runtime_id, engine_uid, tag, enabled) "
        "VALUES (2, ?, ?, 1)", (uid, tag))
    conn.execute(
        "INSERT OR REPLACE INTO runtime_health_scores "
        "(runtime_id, health_score, total_tasks, failed_tasks, completed_tasks, "
        " consecutive_failures, failure_rate, last_status, window_days, updated_at, "
        " failed_tasks_effective, last_failure_at) "
        "VALUES (?, 100, 0, 0, 0, 0, 0.0, '', 7, ?, 0, '')",
        (2, datetime.now(timezone.utc).isoformat()))
    conn.commit()


def _enqueue_via_pipeline(conn, runtime_id, pool_ids, pool_uids):
    task_id = service_mod.enqueue_task(
        agent_session_id="sess-int", runtime_id=runtime_id, prompt="integration-e2e",
        repo_key="gitcode:x/y", agent_type="coder", skill="",
        pool_agent_type="coder", pool_tag="all",
        pool_engine_ids=json.dumps(pool_ids), pool_engine_source="manual")
    row = conn.execute(
        "SELECT engine_uid, pool_engine_uids FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
    assert row and row[1], "enqueue_task 未双写 pool_engine_uids（#646 三键快照缺失）"
    assert json.loads(row[1]) == pool_uids, "pool_engine_uids 快照内容与入队 uid 池不一致"
    return task_id


def _reset_queued(conn, task_id):
    conn.execute("UPDATE agent_tasks SET status='queued', runtime_id=0 WHERE id=?", (task_id,))
    conn.commit()



async def test_i1_v2_claim_by_tag_full_chain(env):
    conn, = env,
    _seed_engine(conn)
    task_id = _enqueue_via_pipeline(conn, runtime_id=0, pool_ids=[2], pool_uids=[UID_A])

    r = await rt.runtime_claim_by_tag_v2(UID_A, "all", None, credential_id=1)
    task = r.get("task") or {}
    assert task.get("id") == task_id, f"v2 claim-by-tag 未领到任务: {r}"
    assert json.loads(task.get("pool_engine_uids") or "[]") == [UID_A]
    row = conn.execute(
        "SELECT status, runtime_id FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
    assert row[0] == "running" and row[1] == 2



async def test_i2_v2_claim_unknown_uid_404(env):
    conn, = env,
    _seed_engine(conn)
    task_id = _enqueue_via_pipeline(conn, runtime_id=0, pool_ids=[2], pool_uids=[UID_A])
    _reset_queued(conn, task_id)
    count_before = conn.execute("SELECT COUNT(*) FROM agent_tasks").fetchone()[0]
    with pytest.raises(HTTPException) as ei:
        await rt.runtime_claim_by_tag_v2("ffffffff-0000-0000-0000-000000000000", "all", None, credential_id=1)
    assert ei.value.status_code == 404
    assert ei.value.detail.get("code") == "UNKNOWN_ENGINE_UID"
    row = conn.execute("SELECT status, runtime_id FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
    assert row[0] == "queued"
    assert conn.execute("SELECT COUNT(*) FROM agent_tasks").fetchone()[0] == count_before



async def test_i3_uid_pool_track_equivalence(env):
    conn, = env,
    _seed_engine(conn)
    task_id = _enqueue_via_pipeline(conn, runtime_id=0, pool_ids=[2], pool_uids=[UID_A])
    conn.execute("UPDATE agent_tasks SET pool_engine_ids='' WHERE id=?", (task_id,))
    conn.commit()
    r = await rt.runtime_claim_by_tag_v2(UID_A, "all", None, credential_id=1)
    task = r.get("task") or {}
    assert task.get("id") == task_id, "uid 池轨等价守卫未放行（ids 镜像缺失被误杀）"



async def test_i4_v1_claim_by_tag_equivalent(env):
    conn, = env,
    _seed_engine(conn)
    task_id = _enqueue_via_pipeline(conn, runtime_id=0, pool_ids=[2], pool_uids=[UID_A])
    r = await rt.runtime_claim_by_tag(2, "all", None, credential_id=1)
    task = r.get("task") or {}
    assert task.get("id") == task_id, f"v1 claim-by-tag 未领到同任务（并存行为漂移）: {r}"
    row = conn.execute("SELECT status, runtime_id FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
    assert row[0] == "running" and row[1] == 2



def test_i5_v2_claim_direct_route(env):
    conn, = env,
    _seed_engine(conn)
    task_id = service_mod.enqueue_task(
        agent_session_id="sess-int", runtime_id=2, prompt="integration-e2e",
        repo_key="gitcode:x/y", agent_type="coder", skill="")
    r = rt.runtime_claim_v2(UID_A, None, credential_id=1)
    task = r.get("task") or {}
    assert task.get("id") == task_id, f"v2 claim 确定路由未领到任务: {r}"
    row = conn.execute("SELECT status, runtime_id FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
    assert row[0] == "running" and row[1] == 2
