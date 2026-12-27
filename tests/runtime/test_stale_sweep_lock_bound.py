import os
import sys
import threading
from datetime import datetime, timedelta, timezone

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.kernel.session_manager import db, db_lock

TID_PREFIX = "t_swb"
ENGINE_ID = 74300
TAG = "coding"
REPO = "gitcode:grape-dev/sweep-bound"


def _iso(seconds_ago: float = 0) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)).isoformat()


def _clean():
    with db_lock:
        c = db.cursor()
        try:
            c.execute("DELETE FROM agent_tasks WHERE id LIKE ?", (TID_PREFIX + "%",))
            c.execute("DELETE FROM engine_capabilities WHERE runtime_id=?", (ENGINE_ID,))
            c.execute("DELETE FROM agent_runtimes WHERE id=?", (ENGINE_ID,))
        except Exception:
            pass
        db.commit()


@pytest.fixture(autouse=True)
def _reset():
    _clean()
    yield
    _clean()


def _mk_engine():
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO agent_runtimes "
            "(id, name, status, healthy, installed, credential_id, last_seen_at, "
            "busy_slots, max_concurrent, probe_status) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (ENGINE_ID, "eng-swb", "online", 1, 1, 0, _iso(0), 0, 64, "ok"))
        c.execute(
            "INSERT INTO engine_capabilities (runtime_id, tag, max_concurrent, enabled) "
            "VALUES (?,?,64,1)", (ENGINE_ID, TAG))
        db.commit()


def _mk_stale_tasks(n: int):
    with db_lock:
        c = db.cursor()
        for i in range(n):
            c.execute(
                "INSERT OR REPLACE INTO agent_tasks (id, status, runtime_id, pool_tag, "
                "pool_engine_ids, pool_engine_source, agent_session_id, issue_session_id, "
                "created_at, agent_type, pool_agent_type, repo_key, event_seq, pending_since, "
                "started_at, errors, attempts, runtime_session_id, prompt, skill_files, "
                "serial_wait_since, no_session_redispatch_count) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (f"{TID_PREFIX}{i:04d}", "queued", 0, TAG, f"[{ENGINE_ID}]", "scene",
                 f"{TID_PREFIX}{i:04d}-sess", TID_PREFIX, _iso(1200), TAG, TAG, REPO, 0, None,
                 None, "", 0, "", "test prompt", "{}", None, 0))
        db.commit()


def test_sweep_processes_at_most_cap_tasks_per_pass(monkeypatch):
    from src.domains.runtime.engine import service as svc

    _mk_engine()
    _mk_stale_tasks(3)
    monkeypatch.setattr(svc, "_STALE_SWEEP_MAX_TASKS", 1)

    seen = {"n": 0}
    real = svc._session_serial_holder

    def _counting(c, tid):
        seen["n"] += 1
        return real(c, tid)

    monkeypatch.setattr(svc, "_session_serial_holder", _counting)
    svc._check_stale_queued_tasks()
    assert seen["n"] == 1, (
        f"单轮判定任务数应受上限约束（上限 1，队列 3），实际 {seen['n']}")


def test_engine_facts_computed_once_per_key_within_a_pass(monkeypatch):
    from src.domains.runtime.engine import service as svc

    _mk_engine()
    _mk_stale_tasks(8)
    monkeypatch.setattr(svc, "_STALE_SWEEP_MAX_TASKS", 8)

    computed = {"n": 0}
    real_facts = svc._engine_facts_uncached

    def _counting_facts(*a, **kw):
        computed["n"] += 1
        return real_facts(*a, **kw)

    monkeypatch.setattr(svc, "_engine_facts_uncached", _counting_facts)
    svc._check_stale_queued_tasks()
    assert computed["n"] <= 4, (
        f"同一轮同一引擎的判定只应实算一次（8 个同仓同池任务），实际 {computed['n']}")

def test_single_lock_holds_at_most_one_task(monkeypatch):
    from src.domains.runtime.engine import service as svc

    _mk_engine()
    _mk_stale_tasks(3)
    monkeypatch.setattr(svc, "_STALE_SWEEP_MAX_TASKS", 3)

    state = {"depth": 0}
    judged = []
    yields = []

    class _Probe:
        def __init__(self):
            self._lock = threading.Lock()
            self._held = 0

        def __enter__(self):
            if self._held == 0:
                self._lock.acquire()
            self._held += 1
            state["depth"] += 1
            return self

        def __exit__(self, *exc):
            state["depth"] -= 1
            self._held -= 1
            if self._held == 0:
                self._lock.release()
            return False

        def try_acquire(self):
            if self._held > 0:
                return False
            ok = self._lock.acquire(blocking=False)
            if ok:
                self._lock.release()
            return ok

    probe = _Probe()
    real_iter = svc._iter_locked_rows

    def _spy_iter(ids, fetch_row):
        for row in real_iter(ids, fetch_row):
            yields.append((state["depth"], probe.try_acquire()))
            yield row

    real_holder = svc._session_serial_holder

    def _spy_holder(c, tid):
        judged.append((tid, state["depth"]))
        return real_holder(c, tid)

    monkeypatch.setattr(svc, "db_lock", probe)
    monkeypatch.setattr(svc, "_iter_locked_rows", _spy_iter)
    monkeypatch.setattr(svc, "_session_serial_holder", _spy_holder)
    svc._check_stale_queued_tasks()

    assert judged, "一轮扫描没有任何任务被判定，用例无效"
    assert all(depth == 0 for _, depth in judged), \
        f"判定体执行时应不持有 db_lock: {judged}"
    assert yields, "一轮扫描在 yield 处未产出任何行，用例无效"
    assert all(depth == 0 and ok for depth, ok in yields), \
        f"yield 处应可非阻塞 acquire 成功且不持锁: {yields}"
