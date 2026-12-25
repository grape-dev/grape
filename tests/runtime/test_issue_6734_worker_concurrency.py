import datetime
import uuid

import pytest

from src.domains.runtime.engine import service
from src.kernel.session_manager import db, db_lock


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


@pytest.fixture
def env():
    tag = uuid.uuid4().hex[:6]
    prefix = f"i6734-{tag}-"
    with db_lock:
        c = db.cursor()
        _cleanup(c, prefix)
        now = _now()
        c.execute(
            "INSERT INTO runtime_credentials (name, token_hash, scope, status, "
            "max_concurrent) VALUES (?, ?, 'global', 'active', 0)",
            (prefix + "cred", prefix + "hash"))
        cid = int(c.lastrowid)
        ids = []
        for suffix in ("a", "b"):
            c.execute(
                "INSERT INTO agent_runtimes (credential_id, name, status, healthy, "
                "installed, max_concurrent, last_seen_at, scope, owner_id, "
                "probe_status, worker_version) "
                "VALUES (?, ?, 'online', 1, 1, 8, ?, 'global', '', 'ok', '1.0.0')",
                (cid, prefix + suffix, now))
            ids.append(int(c.lastrowid))
        for rid in ids:
            c.execute(
                "INSERT INTO engine_capabilities (runtime_id, tag, max_concurrent, "
                "enabled, created_at, updated_at) VALUES (?, 'issue', 8, 1, ?, ?)",
                (rid, now, now))
        db.commit()
    yield {"prefix": prefix, "cid": cid, "rid_a": ids[0], "rid_b": ids[1]}
    with db_lock:
        c = db.cursor()
        _cleanup(c, prefix)
        c.execute("DELETE FROM runtime_credentials WHERE name=?", (prefix + "cred",))
        db.commit()


def _cleanup(c, prefix: str) -> None:
    c.execute("DELETE FROM agent_tasks WHERE repo_key LIKE ?", (prefix + "%",))
    c.execute("DELETE FROM engine_capabilities WHERE runtime_id IN "
              "(SELECT id FROM agent_runtimes WHERE name LIKE ?)", (prefix + "%",))
    c.execute("DELETE FROM agent_runtimes WHERE name LIKE ?", (prefix + "%",))


def _set_worker_max(env, max_concurrent: int) -> None:
    with db_lock:
        db.cursor().execute(
            "UPDATE runtime_credentials SET max_concurrent=? WHERE id=?",
            (int(max_concurrent), env["cid"]))
        db.commit()


def _mk_running(env, runtime_id: int) -> str:
    tid = f"{env['prefix']}run-{uuid.uuid4().hex[:8]}"
    with db_lock:
        db.cursor().execute(
            "INSERT INTO agent_tasks (id, status, runtime_id, agent_session_id, "
            "issue_session_id, created_at, event_seq, agent_type, repo_key, skill, prompt) "
            "VALUES (?, 'running', ?, ?, ?, ?, 1, 'issue', ?, '', 'p')",
            (tid, runtime_id, f"s-{tid}", f"i-{tid}", _now(), env["prefix"] + "repo"))
        db.commit()
    return tid


def _mk_queued(env, seq: int = 9001) -> str:
    tid = f"{env['prefix']}q-{uuid.uuid4().hex[:8]}"
    with db_lock:
        db.cursor().execute(
            "INSERT INTO agent_tasks (id, status, runtime_id, pool_agent_type, pool_tag, "
            "pool_engine_ids, pool_explicit, agent_session_id, issue_session_id, "
            "created_at, event_seq, agent_type, repo_key, skill, prompt) "
            "VALUES (?, 'queued', 0, 'issue', 'issue', '', 0, ?, ?, ?, ?, 'issue', ?, '', 'p')",
            (tid, f"s-{tid}", f"i-{tid}", _now(), seq, env["prefix"] + "repo"))
        db.commit()
    return tid


def _task_status(tid: str) -> str:
    with db_lock:
        row = db.cursor().execute(
            "SELECT status FROM agent_tasks WHERE id=?", (tid,)).fetchone()
    return row[0] if row else ""


def test_worker_saturated_rejects_new_claim_and_keeps_queue(env):
    _set_worker_max(env, 1)
    _mk_running(env, env["rid_a"])
    tid = _mk_queued(env)

    assert service.claim_by_tag("issue", env["rid_b"]) is None
    assert _task_status(tid) == "queued", "任务必须留在队列，不得被丢弃"


def test_worker_below_limit_still_claims(env):
    _set_worker_max(env, 2)
    _mk_running(env, env["rid_a"])
    tid = _mk_queued(env)

    got = service.claim_by_tag("issue", env["rid_b"])
    assert got and got.get("id") == tid
    assert _task_status(tid) == "running"


def test_worker_zero_limit_is_unlimited(env):
    _set_worker_max(env, 0)
    _mk_running(env, env["rid_a"])
    tid = _mk_queued(env)

    got = service.claim_by_tag("issue", env["rid_b"])
    assert got and got.get("id") == tid
    assert _task_status(tid) == "running"


def test_engine_status_reports_worker_saturated_with_active_max(env):
    from src.domains.runtime.engine.dispatch_decision import evaluate_engine_dispatch

    _set_worker_max(env, 1)
    _mk_running(env, env["rid_a"])

    dec = evaluate_engine_dispatch(env["rid_b"], allow_compute=False)
    assert dec["dispatch_blocked"] is True
    assert dec["dispatch_block_reason"] == "worker_saturated"
    assert dec["worker_active"] == 1
    assert dec["worker_max_concurrent"] == 1
    assert dec["dispatch_block_detail"]["active"] == 1
    assert dec["dispatch_block_detail"]["max_concurrent"] == 1


def test_engine_status_worker_zero_not_blocked(env):
    from src.domains.runtime.engine.dispatch_decision import evaluate_engine_dispatch

    _set_worker_max(env, 0)
    _mk_running(env, env["rid_a"])

    dec = evaluate_engine_dispatch(env["rid_b"], allow_compute=False)
    assert dec["dispatch_blocked"] is False
    assert dec["dispatch_block_reason"] == ""
    assert dec["worker_max_concurrent"] == 0


def test_device_view_exposes_worker_max_concurrent(env):
    import time as _time

    from src.domains.mgmt.routes.settings import _build_cred_map, _build_runtime_devices

    _set_worker_max(env, 3)
    cred_map = _build_cred_map(db, db_lock)
    assert cred_map[env["cid"]]["max_concurrent"] == 3

    devices = _build_runtime_devices(
        db, db_lock, cred_map, lambda *a, **k: True, set(), [], _time.time())
    dev = next(d for d in devices if d["credential_id"] == env["cid"])
    assert dev["max_concurrent"] == 3


def test_worker_max_concurrent_schema_column_present():
    from src.kernel.ddl_safety import table_columns

    with db_lock:
        cols = set(table_columns(db.cursor(), "runtime_credentials"))
    assert "max_concurrent" in cols

def _mk_queued_bound(env, runtime_id: int, seq: int = 9002) -> str:
    tid = f"{env['prefix']}qb-{uuid.uuid4().hex[:8]}"
    with db_lock:
        db.cursor().execute(
            "INSERT INTO agent_tasks (id, status, runtime_id, pool_agent_type, pool_tag, "
            "pool_engine_ids, pool_explicit, agent_session_id, issue_session_id, "
            "created_at, event_seq, agent_type, repo_key, skill, prompt) "
            "VALUES (?, 'queued', ?, '', '', '', 0, ?, ?, ?, ?, 'issue', ?, '', 'p')",
            (tid, runtime_id, f"s-{tid}", f"i-{tid}", _now(), seq, env["prefix"] + "repo"))
        db.commit()
    return tid


def test_claim_worker_saturated_rejects_new_claim(env):
    _set_worker_max(env, 1)
    _mk_running(env, env["rid_a"])
    tid = _mk_queued_bound(env, env["rid_b"])

    assert service.claim(env["rid_b"]) is None
    assert _task_status(tid) == "queued", "任务必须留在队列，不得被丢弃"


def test_claim_worker_below_limit_claims(env):
    _set_worker_max(env, 2)
    _mk_running(env, env["rid_a"])
    tid = _mk_queued_bound(env, env["rid_b"])

    got = service.claim(env["rid_b"])
    assert got and got.get("id") == tid
    assert _task_status(tid) == "running"


def test_set_max_concurrent_primitive_via_any_cursor(env):
    from src.domains.runtime import public as rt_public

    assert rt_public.set_runtime_credential_max_concurrent(str(env["cid"]), 5) == 1
    with db_lock:
        row = db.cursor().execute(
            "SELECT max_concurrent FROM runtime_credentials WHERE id=?",
            (env["cid"],)).fetchone()
    assert int(row[0]) == 5
    assert rt_public.set_runtime_credential_max_concurrent(str(env["cid"]), 0) == 1
    with db_lock:
        row = db.cursor().execute(
            "SELECT max_concurrent FROM runtime_credentials WHERE id=?",
            (env["cid"],)).fetchone()
    assert int(row[0]) == 0



def test_claim_credential_id_read_failure_fail_closed(env, monkeypatch):
    import sqlite3

    _set_worker_max(env, 0)
    tid = _mk_queued_bound(env, env["rid_b"])
    real_db = service._rt_db

    class _Cur:
        def __init__(self, inner):
            self._inner = inner

        def execute(self, sql, *args):
            if "credential_id FROM agent_runtimes" in sql:
                raise sqlite3.OperationalError("simulated read failure (i6734 CS3-01)")
            return self._inner.execute(sql, *args)

        def __getattr__(self, name):
            return getattr(self._inner, name)

    class _Db:
        def cursor(self):
            return _Cur(real_db.cursor())

        def __getattr__(self, name):
            return getattr(real_db, name)

    monkeypatch.setattr(service, "_rt_db", _Db())
    try:
        assert service.claim(env["rid_b"]) is None, \
            "credential_id 读取失败必须 fail-closed（本轮不认领）"
    finally:
        monkeypatch.setattr(service, "_rt_db", real_db)
    assert _task_status(tid) == "queued", "任务必须留在队列，不得被丢弃"
