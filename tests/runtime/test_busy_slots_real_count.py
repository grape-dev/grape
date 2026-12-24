import os, sqlite3

import pytest

DB_PATH = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data", "sessions.db")


@pytest.fixture
def env(monkeypatch):
    import src.domains.runtime.engine.service as svc
    from src.kernel.session_manager import db, db_lock
    monkeypatch.setattr(svc, "db", db)
    monkeypatch.setattr(svc, "db_lock", db_lock)

    RID = 970001
    TASKS = [970001, 970002, 970003, 970004, 970005]
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id IN (%s)" % ",".join("?" * len(TASKS)), TASKS)
        c.execute("DELETE FROM agent_runtimes WHERE id=?", (RID,))
        c.execute("DELETE FROM engine_capabilities WHERE runtime_id=?", (RID,))
        c.execute(
            "INSERT INTO agent_runtimes (id, credential_id, name, status, healthy, busy_slots, max_concurrent) "
            "VALUES (?, 0, 'dcount-eng', 'online', 1, 0, 4)", (RID,)
        )
        c.execute(
            "INSERT INTO engine_capabilities (runtime_id, tag, max_concurrent, priority, enabled) "
            "VALUES (?, 'all', 1, 50, 1)", (RID,)
        )
        db.commit()
    yield db, RID, TASKS
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id IN (%s)" % ",".join("?" * len(TASKS)), TASKS)
        c.execute("DELETE FROM agent_runtimes WHERE id=?", (RID,))
        c.execute("DELETE FROM engine_capabilities WHERE runtime_id=?", (RID,))
        db.commit()


def _seed_task(db, db_lock, tid, status, rid, pool_tag="all", sess=None):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO agent_tasks "
            "(id, runtime_id, status, pool_tag, agent_session_id, issue_session_id, started_at, prompt) "
            "VALUES (?,?,?,?,?,?, datetime('now'), 'test')",
            (tid, rid if status in ("running", "dispatched") else 0, status, pool_tag,
             sess or f"d-sess-{tid}", f"d-issue-{tid}"))
        db.commit()


def _count_real(env, statuses=("running", "dispatched")):
    db, rid, _ = env
    ph = ",".join("?" * len(statuses))
    return db.cursor().execute(
        f"SELECT COUNT(*) FROM agent_tasks WHERE runtime_id=? AND status IN ({ph})",
        (rid, *statuses)).fetchone()[0]



def test_engine_busy_reads_real_count_not_column(env):
    import src.domains.runtime.engine.local_claimer as lc
    db, rid, _ = env
    with db.session_manager_db_lock if hasattr(db, "session_manager_db_lock") else __import__("src.kernel.session_manager", fromlist=["db_lock"]).db_lock:
        c = db.cursor()
        c.execute("UPDATE agent_runtimes SET busy_slots=999 WHERE id=?", (rid,))
        db.commit()
    assert lc._engine_busy(rid) is False, "busy_slots=999 但真实 running=0，_engine_busy 应 False（决策看真实 COUNT）"


def test_engine_busy_real_count_full(env):
    import src.domains.runtime.engine.local_claimer as lc
    db, rid, tasks = env
    for i, tid in enumerate(tasks[:4]):
        _seed_task(db, db.session_manager_db_lock if hasattr(db, "session_manager_db_lock") else __import__("src.kernel.session_manager", fromlist=["db_lock"]).db_lock,
                   tid, "running", rid, sess=f"d-sess-{i}")
    _seed_task(db, db.session_manager_db_lock if hasattr(db, "session_manager_db_lock") else __import__("src.kernel.session_manager", fromlist=["db_lock"]).db_lock,
               tasks[4], "queued", rid, sess="d-sess-q")
    assert _count_real(env) == 4
    assert lc._engine_busy(rid) is True, "真实 running=4=max_concurrent，_engine_busy 应 True"



def test_claim_rejected_when_real_count_full(env):
    from src.domains.runtime.engine.service import claim_by_tag
    import src.kernel.session_manager as sm
    db, rid, tasks = env
    for i, tid in enumerate(tasks[:4]):
        _seed_task(db, sm.db_lock, tid, "running", rid, sess=f"d-sess-{i}")
    with sm.db_lock:
        c = db.cursor()
        c.execute("UPDATE agent_runtimes SET busy_slots=0 WHERE id=?", (rid,))
        db.commit()
    _seed_task(db, sm.db_lock, tasks[4], "queued", rid, sess="d-sess-q")
    assert _count_real(env) == 4
    res = claim_by_tag(tag="all", runtime_id=rid)
    assert res is None, "真实 running=4 满载，busy_slots=0 也应由真实 COUNT 拒绝 claim"


def test_claim_allowed_when_real_count_spare(env):
    from src.domains.runtime.engine.service import claim_by_tag
    import src.kernel.session_manager as sm
    db, rid, tasks = env
    _seed_task(db, sm.db_lock, tasks[0], "running", rid, sess="d-sess-0")
    _seed_task(db, sm.db_lock, tasks[1], "queued", rid, sess="d-sess-q")
    with sm.db_lock:
        c = db.cursor()
        c.execute("UPDATE agent_runtimes SET busy_slots=999 WHERE id=?", (rid,))
        db.commit()
    assert _count_real(env) == 1
    res = claim_by_tag(tag="all", runtime_id=rid)
    assert res is not None, "真实 running=1<4，busy_slots=999 不应阻止 claim（决策看真实 COUNT）"



def test_leaked_busy_no_longer_blocks_claim(env):
    from src.domains.runtime.engine.service import claim_by_tag
    import src.kernel.session_manager as sm
    db, rid, tasks = env
    _seed_task(db, sm.db_lock, tasks[0], "running", rid, sess="d-sess-0")
    with sm.db_lock:
        c = db.cursor()
        c.execute("UPDATE agent_runtimes SET busy_slots=4 WHERE id=?", (rid,))
        db.commit()
    with sm.db_lock:
        c = db.cursor()
        c.execute("UPDATE agent_tasks SET status='completed', completed_at=datetime('now') WHERE id=?", (tasks[0],))
        db.commit()
    _seed_task(db, sm.db_lock, tasks[1], "queued", rid, sess="d-sess-q")
    assert _count_real(env) == 0, "真实 running 已归零（终态）"
    res = claim_by_tag(tag="all", runtime_id=rid)
    assert res is not None, "泄漏路径后真实 running=0，应能立即认领（busy_slots=4 僵尸不阻塞）"



def test_snapshot_reconcile_busy_slots(env):
    import src.kernel.session_manager as sm
    db, rid, tasks = env
    from src.domains.runtime.engine.service import refresh_busy_snapshot as fn
    _seed_task(db, sm.db_lock, tasks[0], "running", rid, sess="d-sess-0")
    _seed_task(db, sm.db_lock, tasks[1], "running", rid, sess="d-sess-1")
    with sm.db_lock:
        c = db.cursor()
        c.execute("UPDATE agent_runtimes SET busy_slots=997 WHERE id=?", (rid,))
        db.commit()
    fn(rid)
    v = db.cursor().execute("SELECT busy_slots FROM agent_runtimes WHERE id=?", (rid,)).fetchone()[0]
    assert v == 2, f"快照重算后 busy_slots 应=真实 running 2，got {v}"
    with sm.db_lock:
        c = db.cursor()
        c.execute("UPDATE agent_tasks SET status='completed' WHERE id IN (?,?)", (tasks[0], tasks[1]))
        db.commit()
    fn(rid)
    v = db.cursor().execute("SELECT busy_slots FROM agent_runtimes WHERE id=?", (rid,)).fetchone()[0]
    assert v == 0, f"终态重算后 busy_slots=0，got {v}"



def test_covering_index_runtime_status_exists(env):
    import src.kernel.session_manager as sm
    c = sm.db.cursor()
    row = c.execute(
        "SELECT 1 FROM sqlite_master WHERE type='index' AND tbl_name='agent_tasks' AND name='idx_agent_tasks_runtime_status'"
    ).fetchone()
    assert row, "covering 索引 idx_agent_tasks_runtime_status 应存在"
    plan = c.execute(
        "EXPLAIN QUERY PLAN SELECT COUNT(*) FROM agent_tasks WHERE runtime_id=970001 AND status IN ('running','dispatched')"
    ).fetchall()
    detail = " ".join(str(r[3]) for r in plan)
    assert "COVERING" in detail.upper(), f"COUNT 应走 COVERING INDEX（纯索引扫描），got: {detail}"
