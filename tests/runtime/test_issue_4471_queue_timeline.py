from datetime import datetime, timezone

import pytest

from src.domains.runtime.engine import queue_timeline as qt

CREATED = "2026-11-26T09:40:47.403Z"
STARTED = "2026-11-26T10:46:43.000Z"
COMPLETED = "2026-11-26T11:01:54.347Z"


def _epoch(value: str) -> float:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()



def test_parse_epoch_accepts_z_and_space_and_rejects_garbage():
    assert qt.parse_epoch(CREATED) == _epoch(CREATED)
    assert qt.parse_epoch("2026-11-26 09:40:47") is not None
    assert qt.parse_epoch("") is None
    assert qt.parse_epoch(None) is None
    assert qt.parse_epoch("not-a-time") is None


def test_queue_baseline_takes_max_of_created_and_serial_wait_since():
    assert qt.queue_baseline_epoch(CREATED, "") == _epoch(CREATED)
    later = "2026-11-26T10:00:00Z"
    assert qt.queue_baseline_epoch(CREATED, later) == _epoch(later)
    assert qt.queue_baseline_epoch(CREATED, "2026-11-26T08:00:00Z") == _epoch(CREATED)



def test_timeline_separates_queue_wait_and_execution():
    tl = qt.build_timeline(
        created_at=CREATED, task_started_at=STARTED, completed_at=COMPLETED,
        event_started_at=CREATED, event_completed_at=COMPLETED, duration=911)
    assert tl["queue_wait_seconds"] == 3956
    assert tl["exec_seconds"] == 911
    assert tl["total_seconds"] == 4867
    assert tl["estimated"] is False
    assert tl["sources"]["task_started_at"] == "agent_tasks.started_at"
    assert tl["claimed_at"] is None
    assert tl["sources"]["claimed_at"] == "not_instrumented"


def test_timeline_uses_serial_wait_since_as_queue_baseline():
    rebased = "2026-11-26T10:00:00Z"
    tl = qt.build_timeline(created_at=CREATED, serial_wait_since=rebased,
                           task_started_at=STARTED, completed_at=COMPLETED)
    assert tl["queue_baseline_at"].startswith("2026-11-26T10:00:00")
    assert tl["queue_wait_seconds"] == 2803



def test_waiting_task_queue_wait_uses_now():
    now = _epoch(CREATED) + 1234
    tl = qt.build_timeline(created_at=CREATED, now=now)
    assert tl["task_started_at"] == ""
    assert tl["queue_wait_seconds"] == 1234
    assert tl["exec_seconds"] is None



def test_historical_row_falls_back_to_completed_minus_duration():
    tl = qt.build_timeline(
        created_at=CREATED, event_started_at=CREATED,
        event_completed_at=COMPLETED, duration=911)
    assert tl["task_started_at"].startswith("2026-11-26T10:46:43")
    assert tl["queue_wait_seconds"] == 3956
    assert tl["estimated"] is True
    assert tl["sources"]["task_started_at"] == "completed_at-duration"


def test_missing_task_started_without_duration_stays_unknown():
    tl = qt.build_timeline(created_at=CREATED, event_completed_at=COMPLETED)
    assert tl["task_started_at"] == ""
    assert tl["sources"]["task_started_at"] == "missing"
    assert tl["queue_wait_seconds"] is not None


def test_event_only_timeline_marks_estimated():
    tl = qt.build_timeline(event_started_at=CREATED, event_completed_at=COMPLETED,
                           duration=911)
    assert tl["enqueued_at"].startswith("2026-11-26T09:40:47")
    assert tl["estimated"] is True



def test_phase_waiting_claim_breaches_at_900s():
    phase, breached = qt.classify_waiting_phase(
        status="queued", task_started_at="", waited_seconds=899)
    assert (phase, breached) == (qt.PHASE_WAITING_CLAIM, False)
    phase, breached = qt.classify_waiting_phase(
        status="queued", task_started_at="", waited_seconds=900)
    assert (phase, breached) == (qt.PHASE_WAITING_CLAIM, True)


def test_phase_claimed_no_session_breaches_at_600s():
    phase, breached = qt.classify_waiting_phase(
        status="dispatched", task_started_at="", runtime_session_id="",
        waited_seconds=600)
    assert (phase, breached) == (qt.PHASE_CLAIMED_NO_SESSION, True)
    phase, breached = qt.classify_waiting_phase(
        status="dispatched", task_started_at="", runtime_session_id="sess-1",
        waited_seconds=600)
    assert (phase, breached) == (qt.PHASE_WAITING_CLAIM, False)


def test_phase_serial_session_never_breaches():
    phase, breached = qt.classify_waiting_phase(
        status="queued", task_started_at="", waited_seconds=7200, serialized=True)
    assert phase == qt.PHASE_SERIAL_SESSION
    assert breached is False


def test_started_task_is_running_or_done():
    assert qt.classify_waiting_phase(
        status="running", task_started_at=STARTED, waited_seconds=7200)[0] == qt.PHASE_RUNNING
    assert qt.classify_waiting_phase(
        status="completed", task_started_at=STARTED, waited_seconds=7200)[0] == qt.PHASE_DONE
    assert qt.classify_waiting_phase(
        status="completed", task_started_at="", waited_seconds=7200)[0] == qt.PHASE_DONE

# ── 6. Issue #7815：未领取即终态的等待终点稳定 ─────────────────────────────────

BASE = "2026-12-01T00:00:00Z"
COMPLETED_195 = "2026-12-01T00:03:15Z"
STARTED_120 = "2026-12-01T00:02:00Z"
SERIAL_150 = "2026-12-01T00:02:30Z"
BASE_EPOCH = _epoch(BASE)
CLOCK_EARLY = BASE_EPOCH + 100000
CLOCK_LATE = BASE_EPOCH + 200000


def _two_reads(**kwargs):
    return (qt.build_timeline(**kwargs, now=CLOCK_EARLY),
            qt.build_timeline(**kwargs, now=CLOCK_LATE))


def test_unclaimed_failed_wait_uses_completed_at():
    first, second = _two_reads(created_at=BASE, completed_at=COMPLETED_195)
    for tl in (first, second):
        assert tl["queue_wait_seconds"] == 195
        assert tl["total_seconds"] == 195
        assert tl["exec_seconds"] is None
        assert tl["task_started_at"] == ""
    assert first == second


def test_serial_wait_freezes_at_completed():
    first, second = _two_reads(created_at=BASE, serial_wait_since=SERIAL_150,
                               completed_at=COMPLETED_195)
    for tl in (first, second):
        assert tl["queue_baseline_at"].startswith("2026-12-01T00:02:30")
        assert tl["queue_wait_seconds"] == 45
        assert tl["total_seconds"] == 195
    assert first == second


def test_event_completed_fallback_freezes_wait():
    first, second = _two_reads(created_at=BASE, event_completed_at=COMPLETED_195)
    for tl in (first, second):
        assert tl["queue_wait_seconds"] == 195
        assert tl["total_seconds"] == 195
        assert tl["exec_seconds"] is None
    assert first == second


def test_queued_wait_keeps_growing_with_clock():
    first = qt.build_timeline(created_at=BASE, now=BASE_EPOCH + 3600)
    second = qt.build_timeline(created_at=BASE, now=BASE_EPOCH + 7200)
    assert first["queue_wait_seconds"] == 3600
    assert second["queue_wait_seconds"] == 7200
    assert first["exec_seconds"] is None
    assert second["exec_seconds"] is None


def test_terminal_task_without_completion_does_not_grow_with_clock():
    first = qt.build_timeline(created_at=BASE, status="failed", now=CLOCK_EARLY)
    second = qt.build_timeline(created_at=BASE, status="failed", now=CLOCK_LATE)
    for tl in (first, second):
        assert tl["queue_wait_seconds"] is None
        assert tl["total_seconds"] is None
        assert tl["completed_at"] == ""
    assert first == second


def test_claimed_wait_uses_started_at_and_exec_seconds():
    first, second = _two_reads(created_at=BASE, task_started_at=STARTED_120,
                               completed_at=COMPLETED_195)
    for tl in (first, second):
        assert tl["queue_wait_seconds"] == 120
        assert tl["exec_seconds"] == 75
        assert tl["total_seconds"] == 195
    assert first == second


@pytest.mark.parametrize("terminal_status", ["failed", "cancelled"])
def test_event_detail_top_and_nested_queue_wait_match_and_terminal_is_stable(
        monkeypatch, terminal_status):
    from types import SimpleNamespace

    from src.domains.runtime.routes.events import get_event_detail
    from src.kernel.session_manager import db, db_lock

    repo_key = "issue7815:queue/wait"
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (repo_key, issue_id, event_type, agent_type, title, summary, "
            "status, entity_type, payload, created_at, completed_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (repo_key, "#7815", "a2a_event", "coding", "evt", "s", terminal_status, "", "{}",
             BASE, COMPLETED_195))
        seq = c.lastrowid
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, repo_key, "
            "agent_type, status, prompt, created_at, completed_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (f"t_7815_{seq}", "sess-7815", 0, seq, repo_key, "coding", terminal_status, "",
             BASE, COMPLETED_195))
        db.commit()
    try:
        user = {"id": 1, "username": "tester", "org_id": 0, "auth_type": "api_key"}
        for clock in (CLOCK_EARLY, CLOCK_LATE):
            monkeypatch.setattr(qt, "time", SimpleNamespace(time=lambda c=clock: c))
            detail = get_event_detail(seq, user=user)
            assert detail["queue_wait_seconds"] == 195
            assert detail["queue_timeline"]["queue_wait_seconds"] == 195
            assert detail["queue_timeline"]["total_seconds"] == 195
            assert detail["queue_timeline"]["exec_seconds"] is None
            assert detail["queue_wait_seconds"] == detail["queue_timeline"]["queue_wait_seconds"]
    finally:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM agent_tasks WHERE event_seq=?", (seq,))
            c.execute("DELETE FROM events WHERE seq=?", (seq,))
            db.commit()
