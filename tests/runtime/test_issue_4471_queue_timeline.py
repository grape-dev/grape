from datetime import datetime, timezone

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
