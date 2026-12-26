import json
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.agents import termination_attribution as ta
from src.domains.runtime.agents.failure_info import (
    failure_info_for_exit,
    parse_failure_info,
)
from src.domains.runtime.engine import termination_redispatch as trd

REPO = "gitcode:test/issue6696"
TID = "t_6696_signal"
SEQ = 6696001
_EVENT_ROW = "DELETE FROM events WHERE seq=?"
_TASK_ROW = "DELETE FROM agent_tasks WHERE id=?"


def _clean():
    with db_lock:
        c = db.cursor()
        for sql, params in ((_EVENT_ROW, (SEQ,)), (_TASK_ROW, (TID,))):
            try:
                c.execute(sql, params)
            except Exception:
                pass
        db.commit()


@pytest.fixture(autouse=True)
def _fixture():
    _clean()
    yield
    _clean()


def _seed(status="running", *, attempts=0, errors=None, event_status="running"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (seq, repo_key, event_type, status) "
            "VALUES (?, ?, 'a2a_event', ?)", (SEQ, REPO, event_status))
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, "
            "agent_type, event_type, status, prompt, cwd, skill_files, env_extra, "
            "issue_id, attempts, stream_ended, self_reported, result_text, event_seq, "
            "errors, exit_code, started_at, created_at, failure_category) "
            "VALUES (?, 'sess-6696', 0, ?, 'coding', 'a2a_event', ?, 'x', '', '{}', "
            "'{}', '#6696', ?, 0, 0, 'partial', ?, ?, -15, "
            "'2020-01-01T00:00:00+00:00', '2020-01-01T00:00:00+00:00', '')",
            (TID, REPO, status, attempts, SEQ,
             json.dumps(errors) if errors else None))
        db.commit()


def _task():
    with db_lock:
        c = db.cursor()
        return c.execute(
            "SELECT status, attempts, errors FROM agent_tasks WHERE id=?",
            (TID,)).fetchone()


def _event():
    with db_lock:
        c = db.cursor()
        return c.execute("SELECT status, result FROM events WHERE seq=?", (SEQ,)).fetchone()


def _errors():
    raw = _task()[2]
    return json.loads(raw) if raw else []


def _attr(source="silent_timeout_sigterm"):
    if source == "upgrade_restart":
        returncode, had_output, elapsed, upgrade_window = -15, False, None, True
    elif source == "silent_timeout_sigterm":
        returncode, had_output, elapsed, upgrade_window = -15, False, 900, False
    elif source == "external_kill":
        returncode, had_output, elapsed, upgrade_window = -9, False, None, False
    else:
        returncode, had_output, elapsed, upgrade_window = -15, True, 900, False
    ctx = {
        "worker_version": "git-abc123", "upgrade_window": upgrade_window,
        "oom_score": 42, "parent_chain": ["systemd", "python3"],
    }
    return ta.build_termination_attribution(
        returncode, context=ctx, had_output=had_output, elapsed_seconds=elapsed)


def _frames(attr):
    return [ta.attribution_entry(attr)]



def test_source_classification_and_recoverability(monkeypatch):
    upgrade = {"upgrade_window": True, "worker_version": "v1"}
    assert ta.classify_termination_source(-15, context=upgrade) == "upgrade_restart"
    assert ta.classify_termination_source(-1, context=upgrade) == "upgrade_restart"
    normal = {"upgrade_window": False}
    assert ta.classify_termination_source(
        -15, context=normal, had_output=False, elapsed_seconds=900,
        silent_timeout_seconds=600) == "silent_timeout_sigterm"
    assert ta.classify_termination_source(
        -9, context=normal) == "external_kill"
    assert ta.classify_termination_source(-9, context=upgrade) == "external_kill"
    assert ta.classify_termination_source(
        -15, context=normal, had_output=True, elapsed_seconds=900) == "unknown"
    assert ta.build_termination_attribution(
        -15, context=upgrade)["recoverable"] is False
    assert ta.build_termination_attribution(
        -9, context=normal)["recoverable"] is False
    assert ta.build_termination_attribution(
        -15, context=normal, had_output=False, elapsed_seconds=900)["recoverable"] is True


def test_upgrade_window_env_and_marker(monkeypatch, tmp_path):
    monkeypatch.delenv("GRAPE_UPGRADE_WINDOW", raising=False)
    marker = tmp_path / "upgrade_in_progress"
    monkeypatch.setenv("GRAPE_UPGRADE_MARKER", str(marker))
    assert ta.upgrade_window_active(["python3"]) is False
    marker.write_text("1")
    assert ta.upgrade_window_active(["python3"]) is True
    stale = 3600 * 4
    os.utime(marker, (time.time() - stale, time.time() - stale))
    assert ta.upgrade_window_active(["python3"]) is False
    marker.unlink()
    monkeypatch.setenv("GRAPE_UPGRADE_WINDOW", "1")
    assert ta.upgrade_window_active(["python3"]) is True


def test_failure_info_surfaces_attribution():
    attr = _attr("silent_timeout_sigterm")
    info = failure_info_for_exit(
        _frames(attr), "partial work", -15, cause="unknown_termination",
        error_frames=_frames(attr))
    assert info["termination_source"] == "silent_timeout_sigterm"
    assert info["termination_signal"] == "SIGTERM"
    assert info["recoverable"] is True
    assert not (info.get("retryable") and info.get("suggested_action") == "manual_intervention")
    assert info["worker_context"]["worker_version"] == "git-abc123"
    assert "termination_source=silent_timeout_sigterm" in info["message"]
    parsed = parse_failure_info(json.dumps(info))
    assert parsed["termination_source"] == "silent_timeout_sigterm"
    assert parsed["worker_context"]["oom_score"] == 42



def test_recoverable_redispatch_once():
    _seed()
    out = trd.handle_task_failure(TID, {"id": TID, "event_seq": SEQ, "status": "running",
                                       "attempts": 0},
                                  exit_code=-15,
                                  task_errors=_frames(_attr("silent_timeout_sigterm")))
    assert out["action"] == trd.ACTION_REQUEUED
    status, attempts, _ = _task()
    assert status == "queued"
    assert attempts == 1
    assert _event()[0] == "pending"
    rows = _errors()
    assert any(e.get("error_code") == ta.ATTRIBUTION_ERROR_CODE for e in rows)
    verdict = [e for e in rows if e.get("error_code") == trd.REDISPATCH_CODE][0]
    assert verdict["action"] == trd.ACTION_REQUEUED
    assert verdict["termination_source"] == "silent_timeout_sigterm"
    assert verdict["source_event_seq"] == SEQ


def test_redispatch_exhausted_after_one_attempt():
    _seed(status="running", attempts=1)
    out = trd.handle_task_failure(TID, {"id": TID, "event_seq": SEQ, "status": "running",
                                       "attempts": 1},
                                  exit_code=-15, task_errors=_frames(_attr()))
    assert out["action"] == trd.ACTION_EXHAUSTED
    assert _task()[0] == "running"
    assert out["entry"]["reason"].startswith("attempt_limit_reached")


def test_upgrade_window_skips_redispatch_and_records_reason():
    _seed()
    out = trd.handle_task_failure(
        TID, {"id": TID, "event_seq": SEQ, "status": "running", "attempts": 0},
        exit_code=-15,
        task_errors=_frames(_attr("upgrade_restart")))
    assert out["action"] == trd.ACTION_SKIPPED
    assert out["reason"] == "upgrade_window"
    assert _task()[0] == "running"
    assert out["entry"]["upgrade_window"] is True


def test_external_kill_not_recoverable():
    _seed()
    out = trd.handle_task_failure(
        TID, {"id": TID, "event_seq": SEQ, "status": "running", "attempts": 0},
        exit_code=-9, task_errors=_frames(_attr("external_kill")))
    assert out["action"] == trd.ACTION_NOT_RECOVERABLE
    assert _task()[0] == "running"


def test_old_worker_without_attribution_keeps_existing_path():
    _seed()
    assert trd.handle_task_failure(
        TID, {"id": TID, "event_seq": SEQ, "status": "running", "attempts": 0},
        exit_code=-15, task_errors=[]) is None
    assert _task()[0] == "running"


_E2E_SEED = "DELETE FROM agent_tasks WHERE id=?"
_E2E_EVENT = "DELETE FROM events WHERE seq=?"


def _clean_e2e(tid, seq):
    with db_lock:
        c = db.cursor()
        for sql, args in ((_E2E_SEED, (tid,)), (_E2E_EVENT, (seq,))):
            try:
                c.execute(sql, args)
            except Exception:
                pass
        db.commit()


def _seed_e2e(tid, seq, *, agent_type="issue", status="running", attempts=0,
              result_text="engine partial"):
    _clean_e2e(tid, seq)
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (seq, repo_key, event_type, status) "
            "VALUES (?, ?, 'a2a_event', 'running')", (seq, REPO))
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, "
            "agent_type, event_type, status, prompt, cwd, skill_files, env_extra, "
            "issue_id, attempts, stream_ended, self_reported, result_text, event_seq, "
            "errors, exit_code, started_at, created_at, failure_category) "
            "VALUES (?, 'sess-6696', 0, ?, ?, 'a2a_event', ?, 'x', '', '{}', "
            "'{}', '#6696', ?, 0, 0, ?, ?, NULL, -15, "
            "'2029-01-01T00:00:00+00:00', '2029-01-01T00:00:00+00:00', '')",
            (tid, REPO, agent_type, status, attempts, result_text, seq))
        db.commit()


def _row(tid):
    with db_lock:
        c = db.cursor()
        return c.execute(
            "SELECT status, attempts, errors, result_text FROM agent_tasks WHERE id=?",
            (tid,)).fetchone()


def _event_row(seq):
    with db_lock:
        c = db.cursor()
        return c.execute("SELECT status, result FROM events WHERE seq=?", (seq,)).fetchone()


@pytest.fixture
def _iso(monkeypatch):
    import src.domains.runtime.engine.service as svc
    import src.domains.runtime.engine.backend_failover as bf
    import src.domains.runtime.engine.session_guard as sg
    import src.domains.runtime.engine.sandbox_resource as sr
    import src.domains.runtime.engine.sandbox_setup_retry as ssr
    import src.domains.runtime.engine.transient_retry as tr
    monkeypatch.setattr(tr, "retry_transient_task", lambda *a, **k: False)
    monkeypatch.setattr(bf, "recover_provider_empty_on_complete",
                        lambda *a, **k: "not_backend")
    monkeypatch.setattr(bf, "handle_task_failure", lambda *a, **k: None)
    monkeypatch.setattr(sg, "handle_task_failure", lambda *a, **k: None)
    monkeypatch.setattr(sr, "handle_task_failure", lambda *a, **k: None)
    monkeypatch.setattr(ssr, "handle_task_failure", lambda *a, **k: None)
    monkeypatch.setattr(svc, "_schedule_auto_advance_after_complete",
                        lambda *a, **k: None)
    monkeypatch.setattr(svc, "_notify_terminal_failure", lambda *a, **k: None)
    return svc


def test_complete_task_requeues_recoverable_once(_iso):
    tid, seq = "t_6696_e2e_a", 6696011
    _seed_e2e(tid, seq)
    try:
        _iso.complete_task(tid, "engine partial", exit_code=-15,
                           task_errors=_frames(_attr("silent_timeout_sigterm")))
        status, attempts, errors, _ = _row(tid)
        assert status == "queued"
        assert attempts == 1
        assert _event_row(seq)[0] == "pending"
        verdicts = [e for e in json.loads(errors or "[]")
                    if isinstance(e, dict) and e.get("error_code") == trd.REDISPATCH_CODE]
        assert [v["action"] for v in verdicts] == [trd.ACTION_REQUEUED]
        assert verdicts[0]["source_event_seq"] == seq
    finally:
        _clean_e2e(tid, seq)


def test_complete_task_late_duplicate_after_requeue(_iso):
    tid, seq = "t_6696_e2e_dup", 6696015
    _seed_e2e(tid, seq)
    try:
        _iso.complete_task(tid, "engine partial", exit_code=-15,
                           task_errors=_frames(_attr("silent_timeout_sigterm")))
        assert _row(tid)[0] == "queued"
        assert _row(tid)[1] == 1
        _iso.complete_task(tid, "late duplicate", exit_code=-15,
                           task_errors=_frames(_attr("silent_timeout_sigterm")))
        status, attempts, errors, _ = _row(tid)
        assert status == "queued"
        assert attempts == 1
        assert _event_row(seq)[0] == "pending"
        actions = [e.get("action") for e in json.loads(errors or "[]")
                   if isinstance(e, dict) and e.get("error_code") == trd.REDISPATCH_CODE]
        assert actions == [trd.ACTION_REQUEUED]
    finally:
        _clean_e2e(tid, seq)


def test_complete_task_structured_output_kept_on_signal(_iso):
    tid, seq = "t_6696_e2e_b", 6696012
    structured = json.dumps({"actions": ["opened PR"], "conclusion": "done"})
    _seed_e2e(tid, seq, result_text=structured)
    try:
        _iso.complete_task(tid, structured, exit_code=-15,
                           task_errors=_frames(_attr("unknown")))
        status, _, _, result_text = _row(tid)
        assert status == "completed"
        from src.domains.runtime.event_store import parse_agent_output_json
        parsed = parse_agent_output_json(result_text or "")
        assert parsed and parsed.get("conclusion") == "done"
        assert "termination_signal" not in (result_text or "")
    finally:
        _clean_e2e(tid, seq)


def test_complete_task_upgrade_window_skips_redispatch(_iso):
    tid, seq = "t_6696_e2e_c", 6696013
    _seed_e2e(tid, seq)
    try:
        _iso.complete_task(tid, "engine partial", exit_code=-15,
                           task_errors=_frames(_attr("upgrade_restart")))
        status, attempts, errors, _ = _row(tid)
        assert status != "queued"
        assert attempts == 0
        verdicts = [e for e in json.loads(errors or "[]")
                    if isinstance(e, dict) and e.get("error_code") == trd.REDISPATCH_CODE]
        assert [v["action"] for v in verdicts] == [trd.ACTION_SKIPPED]
        assert verdicts[0]["upgrade_window"] is True
    finally:
        _clean_e2e(tid, seq)


def test_fail_task_redispatch_idempotent(_iso):
    tid, seq = "t_6696_e2e_d", 6696014
    _seed_e2e(tid, seq)
    try:
        _iso.fail_task(tid, "engine exit_code=-15", exit_code=-15,
                       task_errors=_frames(_attr("silent_timeout_sigterm")))
        assert _row(tid)[0] == "queued"
        assert _row(tid)[1] == 1
        _iso.fail_task(tid, "engine exit_code=-15", exit_code=-15,
                       task_errors=_frames(_attr("silent_timeout_sigterm")))
        status, attempts, errors, _ = _row(tid)
        assert status == "queued"
        assert attempts == 1
        requeued = [e for e in json.loads(errors or "[]")
                    if isinstance(e, dict)
                    and e.get("error_code") == trd.REDISPATCH_CODE
                    and e.get("action") == trd.ACTION_REQUEUED]
        assert len(requeued) == 1
    finally:
        _clean_e2e(tid, seq)
