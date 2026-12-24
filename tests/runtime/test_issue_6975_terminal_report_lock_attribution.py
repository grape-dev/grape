import json
from datetime import datetime, timezone

import pytest

from src.domains.runtime.agents.failure_info import (
    build_failure_info,
    failure_info_json,
    parse_failure_info,
)
from src.domains.runtime.engine import cascade, service
from src.kernel.session_manager import db, db_lock

REPO = "gitcode:test6975/repo"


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
        c.execute("DELETE FROM agent_tasks WHERE repo_key LIKE 'gitcode:test6975/%'")
        c.execute("DELETE FROM events WHERE repo_key LIKE 'gitcode:test6975/%'")
        db.commit()


def _cascade_failure_info():
    return failure_info_json(build_failure_info(
        error_type="CascadeConvergeError",
        phase=cascade.FAILURE_PHASE_CASCADE_CONVERGE,
        message="task terminal committed but event terminal cascade failed",
        error_code=cascade.ERROR_CODE_CASCADE_CONVERGE))


def _insert_event(seq, status="running", failure_info=""):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (seq, repo_key, event_type, status, agent_type, "
            "issue_id, scene_id, created_at, failure_info) VALUES "
            "(?, ?, 'a2a_event', ?, 'coding', '#6975', 'scene-6975', ?, ?)",
            (seq, REPO, status, datetime.now(timezone.utc).isoformat(), failure_info))
        db.commit()


def _insert_task(task_id, event_seq, status="running", exit_code=None,
                 result_text=""):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, "
            "issue_id, repo_key, agent_type, prompt, status, created_at, exit_code, "
            "result_text) VALUES (?, 'sess-6975', 0, ?, '#6975', ?, 'coding', 'p', ?, ?, ?, ?)",
            (task_id, event_seq, REPO, status,
             datetime.now(timezone.utc).isoformat(), exit_code, result_text))
        db.commit()


def _event(seq):
    with db_lock:
        return db.cursor().execute(
            "SELECT status, result, cascade_reason, report_missing, failure_info "
            "FROM events WHERE seq=?", (seq,)).fetchone()


def test_lock_aborted_report_carries_converge_attribution():
    _insert_event(69750, failure_info=_cascade_failure_info())
    _insert_task("task-6975-a", 69750, status="completed", exit_code=0, result_text="")

    res = service.converge_event_to_task("task-6975-a")

    assert res["status"] == "converged"
    row = _event(69750)
    assert row[0] == "completed"
    assert row[2] == cascade.REASON_SYNTHESIZED
    assert "｜未收敛原因=cascade_converge" in row[1]
    assert not row[1].startswith(cascade.CASCADE_NOTICE), (
        "归因明确的锁中断补偿不得再写成「原始回报丢失」")
    info = parse_failure_info(row[4])
    assert info.get("error_code") == cascade.ERROR_CODE_CASCADE_CONVERGE
    assert info.get("original_report_missing") is not True
    assert cascade.is_sourceless_compensation(
        result_text=row[1], cascade_reason=row[2], failure_info=info) is False


def test_failure_phase_persisted_after_terminal_commit_with_retry(monkeypatch):
    _insert_event(69751)
    _insert_task("task-6975-b", 69751, status="running")

    def _always_fail_cascade(cursor, event_seq, status, **kw):
        return False

    monkeypatch.setattr(service, "_cascade_event_terminal", _always_fail_cascade)
    real_persist = service._persist_cascade_failure_phase
    calls = {"n": 0}

    def _flaky_persist(cursor, event_seq, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            return False
        return real_persist(cursor, event_seq, **kw)

    monkeypatch.setattr(service, "_persist_cascade_failure_phase", _flaky_persist)
    service.update_task_status("task-6975-b", "completed", exit_code=0,
                               result_text="Agent 结论：终态已提交")

    with db_lock:
        task_status = db.cursor().execute(
            "SELECT status FROM agent_tasks WHERE id=?", ("task-6975-b",)).fetchone()[0]
    assert task_status == "completed", "事件未收敛也必须提交任务终态"
    assert calls["n"] >= 2, "failure_phase 首写失败必须重试"
    info = parse_failure_info(_event(69751)[4])
    assert info.get("phase") == cascade.FAILURE_PHASE_CASCADE_CONVERGE
    assert info.get("error_code") == cascade.ERROR_CODE_CASCADE_CONVERGE


def test_cascade_converge_outranks_stall_phase():
    _insert_event(69752, failure_info=_cascade_failure_info())

    with db_lock:
        c = db.cursor()
        ok = service._cascade_event_terminal(
            c, 69752, "failed", exit_code=1,
            triggered_by=cascade.TRIGGER_CONVERGE_EVENT,
            task_status="failed", task_id="task-6975-c",
            failure_phase="stalled", stalled=True, ignore_backoff=True)
        db.commit()

    assert ok is True
    row = _event(69752)
    assert "｜未收敛原因=cascade_converge" in row[1]
    assert "｜未收敛原因=stalled" not in row[1]
    info = parse_failure_info(row[4])
    assert info.get("phase") == cascade.FAILURE_PHASE_CASCADE_CONVERGE
    assert info.get("error_code") == cascade.ERROR_CODE_CASCADE_CONVERGE


def test_converge_ignores_non_cascade_historical_phase():
    _insert_event(69754, status="running", failure_info=failure_info_json(
        build_failure_info(error_type="Timeout", phase="recover", message="historical")))
    _insert_task("task-6975-d", 69754, status="completed", exit_code=0, result_text="")

    res = service.converge_event_to_task("task-6975-d")

    assert res["status"] == "converged"
    assert "｜未收敛原因=recover" not in _event(69754)[1]


def test_persist_skips_event_already_converged_by_sweeper():
    original = failure_info_json(build_failure_info(
        error_type="ProcessExitError", phase="stalled", message="real failure",
        error_code="PROCESS_EXIT"))
    _insert_event(69753, status="completed", failure_info=original)

    ok = service._persist_cascade_failure_phase_with_retry(69753, reason="late write")

    assert ok is True
    info = parse_failure_info(_event(69753)[4])
    assert info.get("phase") == "stalled"
    assert info.get("error_code") == "PROCESS_EXIT"


def test_lock_wait_classified_as_lock_conflict(monkeypatch):
    seen = {}

    def _boom(cursor, event_seq, **kw):
        raise RuntimeError("(1205, 'Lock wait timeout exceeded')")

    def _capture(reason, stage="update"):
        seen["reason"] = reason
        seen["stage"] = stage
        return {"reason": reason, "stage": stage}

    monkeypatch.setattr(service, "_persist_cascade_failure_phase", _boom)
    monkeypatch.setattr(service._cascade_metrics, "observe_failed", _capture)

    ok = service._persist_cascade_failure_phase_with_retry(69755, reason="locked")

    assert ok is False
    assert seen["reason"] == "lock_conflict"
    assert seen["stage"] == "cascade_failure_phase"


def test_stalled_reason_not_exempted_from_sourceless():
    from src.domains.runtime.agents.failure_info import (
        build_failure_info,
        failure_info_json,
        parse_failure_info,
    )
    _info_raw = failure_info_json(build_failure_info(
        error_type="ProcessExitError", phase="stalled", message="real failure",
        error_code="PROCESS_EXIT"))
    _info = parse_failure_info(_info_raw)
    _text = cascade.build_cascade_result(
        task_status="stalled", prev_event_status="running",
        triggered_by="sweeper", original_reason="stalled")
    assert cascade.is_sourceless_compensation(
        result_text=_text, cascade_reason=cascade.REASON_SYNTHESIZED,
        failure_info=_info) is False
    assert "未收敛原因=stalled" in _text
    _conv_text = cascade.build_cascade_result(
        task_status="completed", prev_event_status="running",
        triggered_by="sweeper", original_reason="cascade_converge")
    assert cascade.is_sourceless_compensation(
        result_text=_conv_text, cascade_reason=cascade.REASON_SYNTHESIZED,
        failure_info={}) is False
