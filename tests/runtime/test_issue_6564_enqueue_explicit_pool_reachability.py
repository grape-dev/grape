import json
from datetime import datetime, timedelta, timezone

import pytest

from src.kernel.session_manager import db, db_lock

REPO = "gitcode:issue6564/repo"
CRED = 6564001
RT = 656401


def _iso(seconds_ago: float = 0) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)).isoformat()


def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM engine_capabilities WHERE runtime_id IN (?,?,?)", (RT, RT + 1, RT + 2))
        c.execute("DELETE FROM agent_runtimes WHERE id IN (?,?,?)", (RT, RT + 1, RT + 2))
        c.execute("DELETE FROM runtime_credentials WHERE id=?", (CRED,))
        c.execute("DELETE FROM agent_tasks WHERE repo_key=?", (REPO,))
        c.execute("DELETE FROM events WHERE seq IN (656401, 656402, 656403, 656404, 656405, 656406, 656407, 656408, 656409)")
        db.commit()


@pytest.fixture(autouse=True)
def _reset():
    _clean()
    yield
    _clean()


def _mk_cred(scope: str = "global", owner_id: str = ""):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO runtime_credentials (id, token_hash, name, device_name, "
            "scope, owner_id, owner_name, status) VALUES (?,?,?,?,?,?,'', 'active')",
            (CRED, "h6564", "c-6564", "dev-6564", scope, owner_id))
        db.commit()


def _mk_engine(rid: int, *, status: str = "online", healthy: int = 1,
               tag: str = "sre", seen_seconds_ago: float = 5,
               broadcast_enabled: int = 1):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO agent_runtimes (id, name, display_name, credential_id, "
            "status, healthy, installed, probe_status, last_seen_at, scope, owner_id, "
            "broadcast_enabled) VALUES (?,?,?,?,?,?,1,'ok',?,'global','',?)",
            (rid, f"eng-{rid}", f"eng-{rid}", CRED, status, healthy, _iso(seen_seconds_ago),
             broadcast_enabled))
        if tag:
            c.execute("INSERT OR REPLACE INTO engine_capabilities (runtime_id, tag, enabled) "
                      "VALUES (?,?,1)", (rid, tag))
        db.commit()


def _mk_event(seq: int):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO events (seq, repo_key, issue_id, event_type, agent_type, "
            "status, created_at) VALUES (?,?,?,?,?, 'running', ?)",
            (seq, REPO, "#6564", "a2a_event", "sre", _iso(1)))
        db.commit()


def _enqueue(engine_ids: list, *, event_seq: int = 656401, pool_tag: str = "sre") -> str:
    from src.domains.runtime.engine import service as svc
    return svc.enqueue_task(
        agent_session_id="sess-6564", runtime_id=0, prompt="p",
        event_seq=event_seq, issue_id="#6564", repo_key=REPO, agent_type="sre",
        pool_agent_type="sre", pool_tag=pool_tag,
        pool_engine_ids=json.dumps(engine_ids), pool_engine_source="scene")


def _task(tid: str):
    with db_lock:
        c = db.cursor()
        c.execute("SELECT status, result_text, errors, queue_parked_until, event_seq "
                  "FROM agent_tasks WHERE id=?", (tid,))
        return c.fetchone()


def _event(seq: int):
    with db_lock:
        c = db.cursor()
        c.execute("SELECT status, result, failure_info FROM events WHERE seq=?", (seq,))
        return c.fetchone()


def _records(errors_text: str) -> list:
    try:
        v = json.loads(errors_text or "")
        return v if isinstance(v, list) else []
    except Exception:
        return []


def test_stale_heartbeat_parks_instead_of_long_queued(monkeypatch):
    monkeypatch.setenv("GRAPE_DISPATCH_TRANSIENT_RETRY_MAX", "3")
    _mk_cred()
    _mk_engine(RT, healthy=1, tag="sre", seen_seconds_ago=600)
    _mk_event(656401)

    tid = _enqueue([RT])
    row = _task(tid)
    assert row[0] == "queued", f"瞬时不可达不得判死，实际 {row[0]}"
    assert row[3], "应写 queue_parked_until 停放截止（秒级离开无限空转）"
    recs = _records(row[2])
    rec = next((r for r in recs if r.get("error_code") == "DISPATCH_TRANSIENT_RETRY"), None)
    assert rec is not None and rec["retryable"] is True, f"应写入瞬时重试记录，实际 {recs}"
    assert _event(656401)[0] == "pending", "瞬时桶事件应保持 pending 交 #5098 重试"


def test_no_tag_physical_unreachable_fails_immediately():
    _mk_cred()
    _mk_engine(RT, healthy=1, tag="other")
    _mk_event(656402)

    tid = _enqueue([RT], event_seq=656402)
    row = _task(tid)
    assert row[0] == "failed", f"永久不可达必须秒级判死，实际 {row[0]}"
    assert "指定引擎集合（1 台）全部不可用" in (row[2] or ""), row[2]
    assert "无对应标签能力" in (row[2] or ""), row[2]
    ev = _event(656402)
    assert ev[0] == "failed"
    fi = json.loads(ev[2] or "{}")
    assert fi.get("error_class") == "dispatch_unreachable_permanent"
    assert fi.get("retryable") is False
    assert fi.get("suggested_action") == "manual_intervention"
    engines = fi.get("engines") or []
    assert len(engines) == 1, f"失败体应结构化逐引擎诊断，实际 {fi}"
    assert engines[0]["engine_id"] == RT
    assert engines[0]["bucket"] == "no_tag"
    assert engines[0]["engine_device"] == "dev-6564"
    assert engines[0]["engine_instance"], "engine_instance 应可由设备名派生"


def test_offline_unhealthy_all_dead_parks(monkeypatch):
    monkeypatch.setenv("GRAPE_DISPATCH_TRANSIENT_RETRY_MAX", "3")
    _mk_cred()
    _mk_engine(RT, status="offline", healthy=0, tag="sre", seen_seconds_ago=600)
    _mk_event(656405)

    tid = _enqueue([RT], event_seq=656405)
    row = _task(tid)
    assert row[0] == "queued", f"离线瞬时桶不得判死，实际 {row[0]}"
    assert row[3], "应写 queue_parked_until 停放截止"
    rec = next((r for r in _records(row[2])
                if r.get("error_code") == "DISPATCH_TRANSIENT_RETRY"), None)
    assert rec is not None and rec["retryable"] is True, row[2]
    assert _event(656405)[0] == "pending", "离线瞬时桶事件应保持 pending 交 #5098 重试"


def test_any_reachable_is_not_misjudged():
    _mk_cred()
    _mk_engine(RT, status="offline", healthy=0, tag="sre", seen_seconds_ago=600)
    _mk_engine(RT + 1, healthy=1, tag="sre", seen_seconds_ago=5)
    _mk_event(656403)

    tid = _enqueue([RT, RT + 1], event_seq=656403)
    row = _task(tid)
    assert row[0] == "queued", f"集合内任一可达不得误判，实际 {row[0]}"
    assert not row[3], "可达时不应写入停放窗口"
    assert _event(656403)[0] == "running", "可达任务不应被动到事件终态"


def test_unhealthy_no_tag_keeps_original_transient_path(monkeypatch):
    monkeypatch.setenv("GRAPE_DISPATCH_TRANSIENT_RETRY_MAX", "3")
    _mk_cred()
    _mk_engine(RT, status="online", healthy=0, tag="other", seen_seconds_ago=5)
    _mk_event(656407)

    tid = _enqueue([RT], event_seq=656407)
    row = _task(tid)
    assert row[0] == "queued", f"低健康分应走瞬时退避而非永久判死，实际 {row[0]}"
    assert row[3], "低健康分应写入停放窗口走原瞬时桶路径"
    rec = next((r for r in _records(row[2])
                if r.get("error_code") == "DISPATCH_TRANSIENT_RETRY"), None)
    assert rec is not None and rec["retryable"] is True, row[2]
    assert _event(656407)[0] == "pending", "原瞬时桶事件应保持 pending 交 #5098 重试"


def test_probe_exception_is_fail_open(monkeypatch):
    from src.domains.runtime.engine import service as svc

    def _boom(*a, **kw):
        raise RuntimeError("probe db down")

    monkeypatch.setattr(svc, "_check_pool_engines_reachable", _boom)
    _mk_cred()
    _mk_engine(RT, healthy=1, tag="sre", seen_seconds_ago=5, broadcast_enabled=0)
    _mk_event(656404)

    tid = _enqueue([RT], event_seq=656404)
    row = _task(tid)
    assert row[0] == "queued", f"探测异常必须 fail-open 保持 queued，实际 {row[0]}"
    assert not row[3], "探测异常不得写入停放窗口（fail-open 应直接跳过闸门）"
    assert not _records(row[2]), "探测异常不得消耗重试次数"
    assert _event(656404)[0] == "running", "探测异常不得改写事件终态/停放"


def test_engine_facts_none_is_fail_open(monkeypatch):
    from src.domains.runtime.engine import service as svc

    monkeypatch.setattr(svc, "_engine_facts", lambda *a, **kw: None)
    _mk_cred()
    _mk_engine(RT, healthy=1, tag="sre", seen_seconds_ago=5)
    _mk_event(656408)

    tid = _enqueue([RT], event_seq=656408)
    row = _task(tid)
    assert row[0] == "queued", f"取数失败不得当成不可达判死/停放，实际 {row[0]}"
    assert not row[3], "取数失败不得写入停放窗口（应按行存在 fail-open）"
    assert not _records(row[2]), "取数失败不得消耗重试次数"
    assert _event(656408)[0] == "running", "取数失败不得改写事件终态"


def test_engine_facts_none_and_missing_row_still_kills(monkeypatch):
    from src.domains.runtime.engine import service as svc

    monkeypatch.setattr(svc, "_engine_facts", lambda *a, **kw: None)
    _mk_cred()
    _mk_event(656409)

    tid = _enqueue([RT], event_seq=656409)
    row = _task(tid)
    assert row[0] == "failed", f"引擎行缺失应永久判死，实际 {row[0]}"
    assert "引擎行缺失" in (row[2] or ""), row[2]
    assert _event(656409)[0] == "failed"


def test_engine_facts_probe_error_is_fail_open(monkeypatch):
    from src.domains.runtime.engine import service as svc
    from src.domains.runtime.engine import queue_starve as qs

    def _boom(*a, **kw):
        raise RuntimeError("facts db down")

    monkeypatch.setattr(svc, "_engine_facts", _boom)
    _structural_calls = []
    monkeypatch.setattr(qs, "should_gate", lambda **kw: True)
    monkeypatch.setattr(qs, "apply_structural_gate",
                        lambda *a, **kw: _structural_calls.append(1))
    _mk_cred()
    _mk_engine(RT, healthy=1, tag="sre", seen_seconds_ago=5)
    _mk_event(656406)

    tid = _enqueue([RT], event_seq=656406)
    row = _task(tid)
    assert row[0] == "queued", f"逐引擎探测异常必须 fail-open，实际 {row[0]}"
    assert not row[3], "逐引擎探测异常不得按 offline 停放"
    assert not _records(row[2]), "逐引擎探测异常不得消耗重试次数"
    assert not _structural_calls, "fail-open 必须显式跳过下游 #4443 结构闸门"
    assert _event(656406)[0] == "running", "逐引擎探测异常不得改写事件终态"
