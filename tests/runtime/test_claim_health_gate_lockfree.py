"""claim_by_tag 锁纪律看护：健康闸在 db_lock 之外、每轮一次（TTL 缓存）。

背景：``health_scorer.is_healthy(force_refresh=True)`` 会现算健康分并落表，不是单行索引读。
原实现在进程级 ``db_lock`` 内按候选循环调用它，队列堆积且队首多被会话串行槽挡住时，
一次认领要连判多个候选，锁被反复按住，同进程 heartbeat / 上报 / 其它引擎认领一起排队。
本用例锁死新口径：

1. 无候选 → 完全不进锁、也不判健康；
2. 有候选 → 健康只判一次，且发生在进锁之前；
3. TTL 内不重复现算，``CLAIM_HEALTH_TTL=0`` 回到每次现算；
4. 不健康 → 本轮不认领且不进锁；
5. 健康判定抛异常 → 按不健康处理（fail-closed）。
"""
import sqlite3
import threading

import pytest

from src.domains.runtime.engine import service as svc


class _CountingLock:
    """记录进锁次数的 RLock 替身。"""

    def __init__(self):
        self.count = 0
        self._lock = threading.RLock()

    def __enter__(self):
        self.count += 1
        self._lock.acquire()
        return self

    def __exit__(self, *exc):
        self._lock.release()
        return False

    def acquire(self, *a, **k):
        self.count += 1
        return self._lock.acquire(*a, **k)

    def release(self):
        return self._lock.release()

    def locked(self):
        return self._lock.locked()


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """最小 runtime 库 + 计数锁 + 认领守卫链桩件。"""
    conn = sqlite3.connect(str(tmp_path / "claim.db"), check_same_thread=False)
    conn.executescript("""
        CREATE TABLE agent_runtimes (
            id INTEGER PRIMARY KEY, max_concurrent INTEGER, credential_id INTEGER,
            installed INTEGER, healthy INTEGER, probe_status TEXT, backend_status TEXT,
            worker_version TEXT, status TEXT, busy_slots INTEGER, name TEXT);
        CREATE TABLE agent_tasks (
            id TEXT PRIMARY KEY, status TEXT, runtime_id INTEGER, started_at TEXT,
            event_seq INTEGER, pool_engine_ids TEXT, pool_tag TEXT, repo_key TEXT,
            user_id INTEGER, created_at TEXT, serial_wait_since TEXT,
            queued_at TEXT, issue_session_id TEXT DEFAULT '', agent_session_id TEXT DEFAULT '',
            event_type TEXT DEFAULT '', engine_priorities TEXT);
        CREATE TABLE events (seq INTEGER PRIMARY KEY, status TEXT, completed_at TEXT, runtime TEXT);
    """)
    conn.execute("INSERT INTO agent_runtimes VALUES (246, 4, 1, 1, 1, 'ok', 'ok', 'test', 'online', 0, 'test-246')")
    conn.commit()

    lock = _CountingLock()
    monkeypatch.setattr(svc, "_rt_db", conn)
    monkeypatch.setattr(svc, "db_lock", lock)

    health = {"answer": True, "calls": [], "lock_at_call": []}

    def _fake_is_healthy(runtime_id, threshold=None, force_refresh=False):
        health["calls"].append(runtime_id)
        health["lock_at_call"].append(lock.count)
        return health["answer"]

    import src.domains.runtime.engine.health_scorer as hs
    monkeypatch.setattr(hs, "is_healthy", _fake_is_healthy)

    plan = {"scope": "global", "owner_id": "", "owner_name": "",
            "has_event_type": False, "candidates": []}
    monkeypatch.setattr(svc, "_claim_by_tag_plan",
                        lambda tag, runtime_id, allow_queue, expected_task_id=None: dict(plan))

    import src.domains.runtime.engine.backend_health as bh
    import src.domains.runtime.engine.engine_select as es
    import src.domains.runtime.engine.instances as inst
    monkeypatch.setattr(bh, "claim_allowed", lambda runtime_id, cursor=None: True)
    monkeypatch.setattr(bh, "note_claim_started", lambda cursor, runtime_id: None)
    monkeypatch.setattr(es, "engine_capability_tags", lambda runtime_id: [])
    monkeypatch.setattr(es, "is_agent_role", lambda tag: False)
    monkeypatch.setattr(inst, "runtime_instance_name", lambda runtime_id: "test")
    monkeypatch.setattr(svc, "_has_verified_executor", lambda *a, **k: True)
    monkeypatch.setattr(svc, "_real_active_count", lambda cursor, runtime_id: 0)
    monkeypatch.setattr(svc, "_selector_guard_blocks", lambda cursor, task_id, runtime_id: False)
    monkeypatch.setattr(svc, "_disk_guard_blocks", lambda cursor, task_id, runtime_id: False)
    monkeypatch.setattr(svc, "_session_serial_holder", lambda cursor, task_id: "")
    monkeypatch.setattr(svc, "_takeover_placeholder_gate", lambda cursor, task_id, allow_queue: (True, ""))
    monkeypatch.setattr(svc, "_claim_priority_gate", lambda cursor, task_id, runtime_id: (False, ""))
    monkeypatch.setattr(svc, "refresh_busy_snapshot", lambda runtime_id, cursor=None: None)
    monkeypatch.setattr(svc, "get_task", lambda task_id: {"id": task_id, "status": "running", "event_seq": 0})
    monkeypatch.setattr(svc, "_CLAIM_HEALTH_CACHE", {})
    monkeypatch.setattr(svc, "_CLAIM_HEALTH_TTL", 30.0)

    return {"conn": conn, "lock": lock, "plan": plan, "health": health}


def _queue_one(conn, task_id="task-1"):
    conn.execute("INSERT INTO agent_tasks (id, status, runtime_id, started_at, event_seq,"
                 " pool_engine_ids, pool_tag, repo_key, user_id, created_at)"
                 " VALUES (?, 'queued', 0, '', 0, '', '', 'org/repo', 0, '2026-01-01T00:00:00')",
                 (task_id,))
    conn.commit()


def test_empty_candidates_returns_without_lock(env):
    lock, health = env["lock"], env["health"]
    for _ in range(20):
        assert svc.claim_by_tag("all", 246) is None
    assert lock.count == 0, lock.count
    assert health["calls"] == [], health["calls"]


def test_health_gate_runs_once_before_lock(env):
    conn, lock, plan, health = env["conn"], env["lock"], env["plan"], env["health"]
    _queue_one(conn)
    plan["candidates"] = ["task-1"]

    claimed = svc.claim_by_tag("all", 246)

    assert claimed and claimed["id"] == "task-1", claimed
    assert health["calls"] == [246], health["calls"]
    assert health["lock_at_call"] == [0], health["lock_at_call"]
    assert lock.count >= 1, lock.count


def test_health_cache_ttl_defers_recompute(env, monkeypatch):
    health = env["health"]
    _queue_one(env["conn"])

    svc._claim_engine_healthy(246)
    svc._claim_engine_healthy(246)
    assert health["calls"] == [246], health["calls"]

    monkeypatch.setattr(svc, "_CLAIM_HEALTH_TTL", 0.0)
    svc._claim_engine_healthy(246)
    svc._claim_engine_healthy(246)
    assert health["calls"] == [246, 246, 246], health["calls"]


def test_unhealthy_engine_neither_claims_nor_locks(env):
    conn, lock, plan, health = env["conn"], env["lock"], env["plan"], env["health"]
    _queue_one(conn)
    plan["candidates"] = ["task-1"]
    health["answer"] = False

    assert svc.claim_by_tag("all", 246) is None
    assert lock.count == 0, lock.count
    row = conn.execute("SELECT status FROM agent_tasks WHERE id='task-1'").fetchone()
    assert row[0] == "queued", row


def test_health_check_exception_fails_closed(env, monkeypatch):
    plan = env["plan"]
    _queue_one(env["conn"])
    plan["candidates"] = ["task-1"]

    import src.domains.runtime.engine.health_scorer as hs
    monkeypatch.setattr(hs, "is_healthy",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))

    assert svc._claim_engine_healthy(246) is False
    assert svc.claim_by_tag("all", 246) is None
    assert env["lock"].count == 0, env["lock"].count