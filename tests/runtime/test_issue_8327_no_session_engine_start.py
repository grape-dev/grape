import json
from datetime import datetime, timedelta, timezone

import pytest

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.agents.failure_info import (
    ENGINE_START_FAILURE_ERROR_TYPE,
    SESSION_PHASE,
    SESSION_START_FAILURE_CODES,
    SESSION_START_PROCESS_EXITED,
    SESSION_START_REGISTER_FAILED,
    SESSION_START_SPAWN_FAILED,
    engine_never_started,
    engine_session_never_started,
    failure_info_for_exit,
    session_start_failure_dict,
    session_start_failure_entry,
    stamp_session_start_failures,
)
from src.domains.runtime.engine import backend_health
from src.domains.runtime.engine import sweep_no_session as sns

RT = 8327
SEQ = 98327


def _iso(seconds_ago: float = 0) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)).isoformat()


def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id LIKE 't_8327%'")
        c.execute("DELETE FROM task_messages WHERE task_id LIKE 't_8327%'")
        c.execute("DELETE FROM events WHERE seq=?", (SEQ,))
        c.execute("DELETE FROM agent_runtimes WHERE id=?", (RT,))
        db.commit()


@pytest.fixture(autouse=True)
def _reset():
    _clean()
    yield
    _clean()


def _seed_runtime(*, fail_count: int = 0):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_runtimes (id, name, credential_id, status, healthy, "
            "installed, busy_slots, max_concurrent, backend_status, circuit_open_until, "
            "circuit_fail_count, circuit_half_open, last_seen_at) "
            "VALUES (?,?,0,'online',1,1,1,4,'','',?,0,?)",
            (RT, "no-session-engine", fail_count, _iso()))


def _seed_task(tid: str = "t_8327a", *, seconds_ago: float = 300,
               errors=None, status: str = "running"):
    started_at = _iso(seconds_ago)
    if errors is not None:
        errors = stamp_session_start_failures(errors, started_at)
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, repo_key, "
            "agent_type, event_type, status, prompt, cwd, skill_files, env_extra, issue_id, "
            "runtime_session_id, started_at, attempts, errors, "
            "no_session_redispatch_count) "
            "VALUES (?,?,?,?,'gitcode:8327/repo','coding','issue_opened',?,'x','','{}','{}',"
            "'#8327','',?,0,?,0)",
            (tid, "sess-" + tid, RT, SEQ, status, started_at,
             json.dumps(errors) if errors is not None else None))
        c.execute("INSERT OR REPLACE INTO events (seq, repo_key, issue_id, event_type, status) "
                  "VALUES (?, 'gitcode:8327/repo', '#8327', 'issue_opened', 'running')", (SEQ,))
        db.commit()


def _task_row(tid: str = "t_8327a"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "SELECT status, runtime_id, started_at, result_text, errors, "
            "no_session_redispatch_count FROM agent_tasks WHERE id=?", (tid,))
        return c.fetchone()


def _runtime_row():
    with db_lock:
        c = db.cursor()
        c.execute(
            "SELECT healthy, backend_status, backend_reason, circuit_open_until, "
            "circuit_fail_count, busy_slots FROM agent_runtimes WHERE id=?", (RT,))
        return c.fetchone()


def _event_row():
    with db_lock:
        c = db.cursor()
        c.execute("SELECT status, failure_info FROM events WHERE seq=?", (SEQ,))
        return c.fetchone()


def test_predicate_session_start_status_suppresses_never_started():
    assert engine_never_started("", None, "") is True
    assert engine_never_started("", None, SESSION_START_REGISTER_FAILED) is False
    assert engine_never_started("", None, SESSION_START_SPAWN_FAILED) is False
    assert engine_never_started("", "2026-12-23T20:11:23+00:00", "") is False
    old_started, new_started = _iso(900), _iso(300)
    entries = json.dumps([{"error_code": SESSION_START_REGISTER_FAILED,
                           "started_at": old_started}])
    assert engine_session_never_started("", None, entries, old_started) is False
    assert engine_session_never_started("", None, entries, new_started) is True


def test_old_worker_payload_without_session_status_falls_back():
    assert engine_never_started("", None) is True
    assert session_start_failure_dict("") == {}
    assert session_start_failure_dict("[]") == {}
    assert session_start_failure_dict(json.dumps([{"error_code": "OTHER"}])) == {}


def test_failure_info_carries_worker_session_register_failure():
    entry = {"error_code": SESSION_START_REGISTER_FAILED,
             "phase": SESSION_PHASE,
             "message": "session_register_failed: task 8327 registration rejected"}
    assert SESSION_START_REGISTER_FAILED in SESSION_START_FAILURE_CODES
    info = failure_info_for_exit(
        None, "session_register_failed", 1,
        error_frames=[entry])
    assert info["error_type"] == ENGINE_START_FAILURE_ERROR_TYPE
    assert info["phase"] == SESSION_PHASE
    assert info["error_code"] == SESSION_START_REGISTER_FAILED
    assert info["session_start_status"] == SESSION_START_REGISTER_FAILED
    assert "session_register_failed" in info["message"]


def test_failure_info_maps_engine_process_nonzero_exit_at_start():
    entry = {"error_code": SESSION_START_PROCESS_EXITED,
             "phase": SESSION_PHASE,
             "message": "engine exited rc=1 before session start"}
    info = failure_info_for_exit(
        [entry], "engine exited rc=1 before session start", 1)
    assert info["error_type"] == ENGINE_START_FAILURE_ERROR_TYPE
    assert info["session_start_status"] == SESSION_START_PROCESS_EXITED
    assert "rc=1" in info["message"]


def test_sweep_skips_task_with_reported_session_start_failure():
    _seed_runtime()
    _seed_task(errors=[{"error_code": SESSION_START_REGISTER_FAILED,
                        "phase": SESSION_PHASE,
                        "message": "session_register_failed"}])

    fixed = sns.sweep_claim_without_session_once()

    assert fixed == 0
    status, _rid, _sa, result_text, errors, _rc = _task_row()
    assert status == "running", "已上报启动失败不得按从未启动直接判死"
    assert ENGINE_START_FAILURE_ERROR_TYPE not in (result_text or "")
    assert SESSION_START_REGISTER_FAILED in (errors or "")


def test_sweep_fail_records_runtime_no_session_aggregate_count():
    _seed_runtime(fail_count=0)
    _seed_task()

    fixed = sns.sweep_claim_without_session_once()

    assert fixed == 1
    status, *_ = _task_row()
    assert status == "failed"
    healthy, backend_status, _reason, until, fail_count, busy = _runtime_row()
    assert int(fail_count) == 1, "判死前必须累加 runtime 维度 no-session 计数"
    assert healthy == 0 and until, "计数命中应驱逐该 runtime（禁止继续认领）"
    assert backend_health.claim_allowed(RT) is False
    assert busy == 0


def test_sweep_redispatches_to_other_runtime_at_evict_threshold():
    threshold = backend_health.NO_SESSION_EVICT_THRESHOLD
    _seed_runtime(fail_count=threshold - 1)
    _seed_task()

    fixed = sns.sweep_claim_without_session_once()

    assert fixed == 0, "达到驱逐阈值应换引擎重派而非直接判死"
    status, runtime_id, started_at, _rt, errors, redispatch_count = _task_row()
    assert status == "queued"
    assert int(runtime_id) == 0
    assert started_at is None
    assert int(redispatch_count) == 1
    entries = json.loads(errors or "[]")
    assert any(isinstance(e, dict) and e.get("error_code") == "NO_SESSION_REDISPATCH"
               for e in entries), errors
    assert _event_row()[0] == "pending"
    assert backend_health.claim_allowed(RT) is False
    assert _runtime_row()[5] == 0


def test_sweep_redispatch_is_bounded_to_one_per_task():
    threshold = backend_health.NO_SESSION_EVICT_THRESHOLD
    _seed_runtime(fail_count=threshold - 1)
    _seed_task(errors=[{"error_code": "NO_SESSION_REDISPATCH",
                        "redispatch_attempt": 1,
                        "reason": "no_session_evict"}])

    fixed = sns.sweep_claim_without_session_once()

    assert fixed == 1, "已重派过的任务再次命中驱逐阈值应按无会话失败终态收敛"
    status, _rid, _sa, _rt, errors, redispatch_count = _task_row()
    assert status == "failed"
    assert int(redispatch_count) == 0, "不得再次累加跨引擎重派"
    entries = json.loads(errors or "[]")
    assert sum(1 for e in entries
               if isinstance(e, dict) and e.get("error_code") == "NO_SESSION_REDISPATCH"
               ) == 1, errors


def test_recover_orphans_skips_never_started_for_reported_session_failure():
    from src.domains.runtime.routes.runtime import runtime_recover_orphans

    _seed_runtime()
    _seed_task(errors=[{"error_code": SESSION_START_SPAWN_FAILED,
                        "phase": SESSION_PHASE,
                        "message": "spawn failed: OSError"}])

    resp = runtime_recover_orphans(RT, None, credential_id=0)

    assert "t_8327a" in resp["recovered"], resp
    status, runtime_id, *_ = _task_row()
    assert status == "queued"
    assert int(runtime_id) == 0, "已上报启动失败应走常规孤儿重派换引擎"
    ev_status, failure_info = _event_row()
    assert ev_status != "failed" or ENGINE_START_FAILURE_ERROR_TYPE not in (failure_info or "")


def test_session_failure_entry_redacts_dynamic_error_text():
    pwd_word = "pass" + "word"
    entry = session_start_failure_entry(
        SESSION_START_SPAWN_FAILED,
        f"engine start failed: token=abc123secret {pwd_word}=hunter2 "
        "https://user:pass@example.com/x")

    assert "abc123secret" not in entry["message"]
    assert "hunter2" not in entry["message"]
    assert "[REDACTED]" in entry["message"]


def test_historical_session_failure_does_not_suppress_next_attempt_sweep():
    _seed_runtime()
    _seed_task(seconds_ago=300, errors=[{
        "error_code": SESSION_START_REGISTER_FAILED,
        "phase": SESSION_PHASE,
        "message": "session_register_failed",
        "started_at": _iso(900),
    }])

    fixed = sns.sweep_claim_without_session_once()

    assert fixed == 1, "历史 attempt 的 session 失败条目不得抑制新 attempt 判死"
    status, *_ = _task_row()
    assert status == "failed"


def test_historical_session_failure_does_not_suppress_next_attempt_recover_orphans():
    from src.domains.runtime.routes.runtime import runtime_recover_orphans

    _seed_runtime()
    _seed_task(seconds_ago=600, errors=[{
        "error_code": SESSION_START_SPAWN_FAILED,
        "phase": SESSION_PHASE,
        "message": "spawn failed: OSError",
        "started_at": _iso(1200),
    }])

    resp = runtime_recover_orphans(RT, None, credential_id=0)

    assert "t_8327a" in resp["force_failed"], resp
    status, *_ = _task_row()
    assert status == "failed"
    _healthy, _backend, _reason, _until, fail_count, _busy = _runtime_row()
    assert int(fail_count) == 1, "只应为当前 attempt 累加一次 no-session 计数"


def test_fail_task_persists_worker_session_failure_detail():
    from src.domains.runtime.engine import service

    _seed_runtime()
    _seed_task()
    entry = {"error_code": SESSION_START_REGISTER_FAILED,
             "phase": SESSION_PHASE,
             "reason": SESSION_START_REGISTER_FAILED,
             "message": "session_register_failed: old active session could not be closed"}
    service.fail_task(
        "t_8327a", entry["message"], exit_code=1,
        error_code=SESSION_START_REGISTER_FAILED, task_errors=[entry])

    status, _rid, _sa, result_text, errors, _rc = _task_row()
    assert status == "failed"
    persisted = json.loads(errors or "[]")
    assert any(isinstance(e, dict)
               and e.get("error_code") == SESSION_START_REGISTER_FAILED
               and e.get("phase") == SESSION_PHASE for e in persisted), persisted
    assert SESSION_START_REGISTER_FAILED in (result_text or "")
    ev_status, failure_info = _event_row()
    assert ev_status == "failed"
    info = json.loads(failure_info or "{}")
    assert info.get("error_type") == ENGINE_START_FAILURE_ERROR_TYPE
    assert info.get("error_code") == SESSION_START_REGISTER_FAILED
    assert info.get("session_start_status") == SESSION_START_REGISTER_FAILED
    assert "could not be closed" in (info.get("message") or "")


def test_recover_orphans_redispatches_reported_session_failure_at_threshold():
    from src.domains.runtime.routes.runtime import runtime_recover_orphans

    threshold = backend_health.NO_SESSION_EVICT_THRESHOLD
    _seed_runtime(fail_count=threshold - 1)
    _seed_task(errors=[{"error_code": SESSION_START_SPAWN_FAILED,
                        "phase": SESSION_PHASE,
                        "message": "spawn failed: OSError"}])

    resp = runtime_recover_orphans(RT, None, credential_id=0)

    assert "t_8327a" in resp["recovered"], resp
    status, runtime_id, started_at, _rt, errors, redispatch_count = _task_row()
    assert status == "queued"
    assert int(runtime_id) == 0
    assert started_at is None
    assert int(redispatch_count) == 1
    entries = json.loads(errors or "[]")
    assert any(isinstance(e, dict) and e.get("error_code") == "NO_SESSION_REDISPATCH"
               for e in entries), errors
    _healthy, _backend, _reason, _until, fail_count, busy = _runtime_row()
    assert int(fail_count) == threshold
    assert backend_health.claim_allowed(RT) is False
    assert busy == 0


def test_recover_orphans_does_not_double_count_repeated_calls_for_same_attempt():
    from src.domains.runtime.routes.runtime import runtime_recover_orphans

    _seed_runtime(fail_count=0)
    _seed_task(seconds_ago=60, errors=[{
        "error_code": SESSION_START_REGISTER_FAILED,
        "phase": SESSION_PHASE,
        "message": "session_register_failed"}])

    first = runtime_recover_orphans(RT, None, credential_id=0)
    second = runtime_recover_orphans(RT, None, credential_id=0)

    assert "t_8327a" in first["skipped_young"], first
    assert "t_8327a" in second["skipped_young"], second
    assert int(_runtime_row()[4]) == 1, "同一 attempt 重复调用只累计一次 no-session 失败"
    status, *_ = _task_row()
    assert status == "running"


def test_recover_orphans_aborts_when_no_session_record_fails(monkeypatch):
    from src.domains.runtime.routes.runtime import runtime_recover_orphans

    _seed_runtime(fail_count=0)
    _seed_task(seconds_ago=60, errors=[{
        "error_code": SESSION_START_SPAWN_FAILED,
        "phase": SESSION_PHASE,
        "message": "spawn failed: OSError"}])

    def _boom(*args, **kwargs):
        raise RuntimeError("blacklist db down")

    monkeypatch.setattr(backend_health, "note_no_session_blacklist", _boom)

    resp = runtime_recover_orphans(RT, None, credential_id=0)

    assert resp.get("error") == "no_session_record_failed", resp
    assert resp["recovered"] == [] and resp["force_failed"] == []
    assert int(_runtime_row()[4]) == 0
    status, *_ = _task_row()
    assert status == "running"


def test_sweep_aborts_when_no_session_record_fails(monkeypatch):
    _seed_runtime(fail_count=0)
    _seed_task()

    def _boom(*args, **kwargs):
        raise RuntimeError("blacklist db down")

    monkeypatch.setattr(backend_health, "note_no_session_blacklist", _boom)

    fixed = sns.sweep_claim_without_session_once()

    assert fixed == 0
    assert int(_runtime_row()[4]) == 0
