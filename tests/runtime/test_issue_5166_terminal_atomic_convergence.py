import json
from datetime import datetime, timezone

import pytest

from src.domains.runtime.engine import cascade, service
from src.kernel.session_manager import db, db_lock

REPO = "gitcode:test5166/repo"


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setenv("CASCADE_ATOMIC_RETRY_ATTEMPTS", "2")
    monkeypatch.setenv("CASCADE_ATOMIC_RETRY_BASE_SECONDS", "0.001")
    service._reset_cascade_failure_backoff()
    _purge()
    yield
    service._reset_cascade_failure_backoff()
    _purge()


def _purge():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE repo_key LIKE 'gitcode:test5166/%'")
        c.execute("DELETE FROM events WHERE repo_key LIKE 'gitcode:test5166/%'")
        db.commit()


def _insert_event(seq, status="running"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (seq, repo_key, event_type, status, agent_type, "
            "issue_id, scene_id, created_at) VALUES (?, ?, 'a2a_event', ?, 'coding', "
            "'#5166', 'scene-5166', ?)",
            (seq, REPO, status, datetime.now(timezone.utc).isoformat()))
        db.commit()


def _insert_task(task_id, event_seq, status="running", exit_code=None,
                 result_text=""):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, "
            "issue_id, repo_key, agent_type, prompt, status, created_at, exit_code, "
            "result_text) VALUES (?, 'sess-5166', 0, ?, '#5166', ?, 'coding', 'p', ?, ?, ?, ?)",
            (task_id, event_seq, REPO, status,
             datetime.now(timezone.utc).isoformat(), exit_code, result_text))
        db.commit()


def _event(seq):
    with db_lock:
        return db.cursor().execute(
            "SELECT status, result, cascade_reason, report_missing, failure_info, "
            "completed_at FROM events WHERE seq=?", (seq,)).fetchone()


def _task(task_id):
    with db_lock:
        return db.cursor().execute(
            "SELECT status, result_text FROM agent_tasks WHERE id=?",
            (task_id,)).fetchone()


def _failure_info(raw):
    return json.loads(raw) if raw else {}




def test_same_transaction_converges_with_real_result_not_compensation():
    _insert_event(51660, status="running")
    _insert_task("task-5166-a", 51660, status="running")
    service.update_task_status("task-5166-a", "completed", exit_code=0,
                               result_text="Agent 结论：已完成 #5166 实现")
    assert _task("task-5166-a")[0] == "completed"
    row = _event(51660)
    assert row[0] == "completed"
    assert row[1] == "Agent 结论：已完成 #5166 实现"
    assert not row[1].startswith(cascade.CASCADE_NOTICE)
    assert row[2] == cascade.REASON_BACKFILLED
    assert int(row[3]) == 1




def test_transient_cascade_failure_retries_and_converges(monkeypatch):
    _insert_event(51661, status="running")
    _insert_task("task-5166-b", 51661, status="running")
    _real = service._cascade_event_terminal
    calls = {"n": 0}

    def _flaky(cursor, event_seq, status, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            return False
        return _real(cursor, event_seq, status, **kw)

    monkeypatch.setattr(service, "_cascade_event_terminal", _flaky)
    service.update_task_status("task-5166-b", "completed", exit_code=0,
                               result_text="Agent 结论：重试后成功")
    assert calls["n"] >= 2
    assert _task("task-5166-b")[0] == "completed"
    row = _event(51661)
    assert row[0] == "completed"
    assert row[1] == "Agent 结论：重试后成功"
    assert not row[1].startswith(cascade.CASCADE_NOTICE)




def test_repeated_convergence_is_idempotent_noop():
    _insert_event(51662, status="running")
    _insert_task("task-5166-c", 51662, status="completed", exit_code=0,
                 result_text="Agent 结论：幂等基线")
    first = service.converge_event_to_task("task-5166-c")
    assert first["status"] == "converged"
    row_before = _event(51662)
    second = service.converge_event_to_task("task-5166-c")
    assert second["status"] == "noop"
    row_after = _event(51662)
    assert row_after[:4] == row_before[:4]
    assert row_after[5] == row_before[5], "completed_at 不得被二次写入"




def test_retry_exhaustion_records_failure_phase(monkeypatch):
    _insert_event(51663, status="running")
    _insert_task("task-5166-d", 51663, status="running")
    calls = {"n": 0}

    def _always_fail(cursor, event_seq, status, **kw):
        calls["n"] += 1
        return False

    monkeypatch.setattr(service, "_cascade_event_terminal", _always_fail)
    service.update_task_status("task-5166-d", "completed", exit_code=0,
                               result_text="Agent 结论：终态已提交")
    assert calls["n"] == 2
    assert _task("task-5166-d")[0] == "completed"
    row = _event(51663)
    assert row[0] == "running", "事件写始终失败时保留 running，交给 sweeper 重试"
    info = _failure_info(row[4])
    assert info.get("phase") == cascade.FAILURE_PHASE_CASCADE_CONVERGE
    assert info.get("error_code") == cascade.ERROR_CODE_CASCADE_CONVERGE


def test_converge_exhaustion_returns_failed_with_failure_phase(monkeypatch):
    _insert_event(51664, status="running")
    _insert_task("task-5166-e", 51664, status="completed", exit_code=0,
                 result_text="Agent 结论：补偿基线")

    def _always_fail(cursor, event_seq, status, **kw):
        return False

    monkeypatch.setattr(service, "_cascade_event_terminal", _always_fail)
    res = service.converge_event_to_task("task-5166-e")
    assert res["status"] == "failed"
    info = _failure_info(_event(51664)[4])
    assert info.get("phase") == cascade.FAILURE_PHASE_CASCADE_CONVERGE




def test_synthesized_compensation_remains_structured_not_agent_conclusion():
    _insert_event(51665, status="running")
    _insert_task("task-5166-f", 51665, status="completed", exit_code=0,
                 result_text="")
    service.converge_event_to_task("task-5166-f")
    row = _event(51665)
    assert row[1].startswith(cascade.CASCADE_NOTICE)
    assert row[2] == cascade.REASON_SYNTHESIZED
    meta = cascade.display_meta(
        cascade_reason=row[2], report_missing=row[3],
        triggered_by=cascade.TRIGGER_CONVERGE_EVENT, task_status="completed",
        prev_event_status="running", result_text=row[1])
    assert meta["result_kind"] == "system_compensation_synthesized"
    assert meta["is_agent_conclusion"] is False



def test_last_attempt_success_does_not_carry_cascade_phase(monkeypatch):
    _insert_event(51666, status="running")
    _insert_task("task-5166-g", 51666, status="running")
    _real = service._cascade_event_terminal
    calls = {"n": 0}

    def _fail_then_ok(cursor, event_seq, status, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            return False
        return _real(cursor, event_seq, status, **kw)

    monkeypatch.setattr(service, "_cascade_event_terminal", _fail_then_ok)
    service.update_task_status("task-5166-g", "failed", exit_code=1,
                               result_text="Agent 结论：执行失败但已真实收敛")
    assert calls["n"] == 2
    row = _event(51666)
    assert row[0] == "failed"
    assert row[1] == "Agent 结论：执行失败但已真实收敛"
    info = _failure_info(row[4])
    assert info.get("phase") != cascade.FAILURE_PHASE_CASCADE_CONVERGE


def test_converge_last_attempt_success_has_no_cascade_phase(monkeypatch):
    _insert_event(51667, status="running")
    _insert_task("task-5166-h", 51667, status="failed", exit_code=1,
                 result_text="Agent 结论：失败但真实结论已补偿回填")
    _real = service._cascade_event_terminal
    calls = {"n": 0}

    def _fail_then_ok(cursor, event_seq, status, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            return False
        return _real(cursor, event_seq, status, **kw)

    monkeypatch.setattr(service, "_cascade_event_terminal", _fail_then_ok)
    res = service.converge_event_to_task("task-5166-h")
    assert res["status"] == "converged"
    assert calls["n"] == 2
    info = _failure_info(_event(51667)[4])
    assert info.get("phase") != cascade.FAILURE_PHASE_CASCADE_CONVERGE


def test_atomic_retry_delay_applies_jitter(monkeypatch):
    monkeypatch.setenv("CASCADE_ATOMIC_RETRY_BASE_SECONDS", "0.1")
    monkeypatch.setenv("CASCADE_ATOMIC_RETRY_JITTER_RATIO", "0.5")
    delays = {cascade.atomic_retry_delay(1) for _ in range(100)}
    assert len(delays) > 1, "纯指数退避无抖动会让 4 副本齐步重试"
    assert all(0.05 <= d <= 0.15 for d in delays)


def test_atomic_retry_delay_jitter_can_be_disabled(monkeypatch):
    monkeypatch.setenv("CASCADE_ATOMIC_RETRY_BASE_SECONDS", "0.1")
    monkeypatch.setenv("CASCADE_ATOMIC_RETRY_JITTER_RATIO", "0")
    assert cascade.atomic_retry_delay(1) == pytest.approx(0.1)
    assert cascade.atomic_retry_delay(2) == pytest.approx(0.2)
