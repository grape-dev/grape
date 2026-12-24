"""stale queued 扫描的锁持有有界性。

现场形态：队列积压数百时，_check_stale_queued_tasks 在一次 db_lock 持有期内逐任务判定，
每任务每引擎重跑同一批 SELECT + claim_allowed，锁被持有到分钟级 → claim 侧线程池被等锁
请求占满 → 领取停摆 → 积压继续涨。这里钉住两条不变量：

1. 单轮判定的任务数受 _STALE_SWEEP_MAX_TASKS 约束，不随队列深度增长；
2. 同一轮内同一 (引擎, 池标签, 仓, 用户, 广播口径) 的引擎事实只算一次。
"""
import os
import sys
from datetime import datetime, timedelta, timezone

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.kernel.session_manager import db, db_lock  # noqa: E402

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
    """入队超过硬窗口的任务：判定会走到归因分类。"""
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
    """单次 db_lock 持有期内只判 1 个任务（修复前是一整轮都在这把锁里）。

    现场意义：一次持锁 6~9 秒会把 40 个线程池的 claim/heartbeat 全排成队（P1「db_lock
    排队线程过多」的触发面），按任务切碎后单次持锁 ≈ 一个任务的成本（~1s）。
    """
    from src.domains.runtime.engine import service as svc

    _mk_engine()
    _mk_stale_tasks(3)
    monkeypatch.setattr(svc, "_STALE_SWEEP_MAX_TASKS", 3)

    state = {"serial": 0, "depth": 0}
    judged = []

    class _Probe:
        def __enter__(self):
            state["serial"] += 1
            state["depth"] += 1
            return self

        def __exit__(self, *exc):
            state["depth"] -= 1
            return False

    real_holder = svc._session_serial_holder

    def _spy_holder(c, tid):
        if state["depth"] > 0:
            judged.append((state["serial"], tid))
        return real_holder(c, tid)

    monkeypatch.setattr(svc, "db_lock", _Probe())
    monkeypatch.setattr(svc, "_session_serial_holder", _spy_holder)
    svc._check_stale_queued_tasks()

    per_lock = {}
    for serial, tid in judged:
        per_lock.setdefault(serial, set()).add(tid)
    assert judged, "一轮扫描没有任何任务被判定，用例无效"
    multi = {s: sorted(t) for s, t in per_lock.items() if len(t) > 1}
    assert not multi, f"同一把锁内判了多个任务: {multi}"
    assert len({s for s, _ in judged}) == len({t for _, t in judged}), \
        "每个任务都应在各自独立的锁内判定"
