from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Any, Optional

from src.kernel.task_states import TERMINAL_TASK_STATUSES

PHASE_WAITING_CLAIM = "waiting_claim"
PHASE_CLAIMED_NO_SESSION = "claimed_no_session"
PHASE_SERIAL_SESSION = "serial_session"
PHASE_RUNNING = "running"
PHASE_DONE = "done"

DEFAULT_WAIT_TIMEOUT_SECONDS = 900
DEFAULT_NO_SESSION_TIMEOUT_SECONDS = 600


def parse_epoch(value: Any) -> Optional[float]:
    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except Exception:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _iso(epoch: Optional[float]) -> str:
    if epoch is None:
        return ""
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat()


def _seconds(later: Optional[float], earlier: Optional[float]) -> Optional[int]:
    if later is None or earlier is None:
        return None
    return int(round(max(0.0, float(later) - float(earlier))))


def queue_baseline_epoch(created_at: Any, serial_wait_since: Any = "") -> Optional[float]:
    epochs = [e for e in (parse_epoch(created_at), parse_epoch(serial_wait_since)) if e is not None]
    return max(epochs) if epochs else None


def classify_waiting_phase(*, status: str, task_started_at: Any = "",
                           runtime_session_id: str = "", waited_seconds: Optional[int] = None,
                           wait_timeout_seconds: int = DEFAULT_WAIT_TIMEOUT_SECONDS,
                           no_session_timeout_seconds: int = DEFAULT_NO_SESSION_TIMEOUT_SECONDS,
                           serialized: bool = False) -> tuple[str, bool]:
    st = (status or "").strip().lower()
    if (str(task_started_at or "")).strip():
        return (PHASE_DONE if st in TERMINAL_TASK_STATUSES else PHASE_RUNNING), False
    if st in TERMINAL_TASK_STATUSES:
        return PHASE_DONE, False
    if st == "dispatched" and not (runtime_session_id or "").strip():
        phase = PHASE_CLAIMED_NO_SESSION
        threshold = int(no_session_timeout_seconds)
    else:
        phase = PHASE_WAITING_CLAIM
        threshold = int(wait_timeout_seconds)
    if serialized:
        return PHASE_SERIAL_SESSION, False
    return phase, bool(waited_seconds is not None and waited_seconds >= threshold)


def build_timeline(*, created_at: Any = "", serial_wait_since: Any = "",
                   task_started_at: Any = "", completed_at: Any = "",
                   first_message_at: Any = "", event_started_at: Any = "",
                   event_completed_at: Any = "", duration: Any = None,
                   now: Optional[float] = None) -> dict:
    _now = time.time() if now is None else float(now)
    estimated = False

    enqueued_epoch = parse_epoch(created_at)
    if enqueued_epoch is None:
        enqueued_epoch = parse_epoch(event_started_at)
        if enqueued_epoch is not None:
            estimated = True

    baseline_epoch = queue_baseline_epoch(created_at, serial_wait_since)
    _baseline_estimated = False
    if baseline_epoch is None:
        baseline_epoch = parse_epoch(event_started_at)
        if baseline_epoch is not None:
            _baseline_estimated = True
            estimated = True

    session_epoch = parse_epoch(first_message_at)

    started_epoch = parse_epoch(task_started_at)
    if started_epoch is None:
        completed_epoch_hint = parse_epoch(event_completed_at) or parse_epoch(completed_at)
        try:
            _dur = None if duration in (None, "") else float(duration)
        except Exception:
            _dur = None
        if completed_epoch_hint is not None and _dur is not None and _dur >= 0:
            started_epoch = max(0.0, completed_epoch_hint - _dur)
            estimated = True

    completed_epoch = parse_epoch(completed_at) or parse_epoch(event_completed_at)

    queue_wait = _seconds(started_epoch if started_epoch is not None else _now, baseline_epoch)
    exec_seconds = _seconds(completed_epoch, started_epoch)
    total_seconds = _seconds(completed_epoch if completed_epoch is not None else _now,
                             enqueued_epoch)
    enqueued_to_session = _seconds(session_epoch, enqueued_epoch)

    return {
        "enqueued_at": _iso(enqueued_epoch),
        "queue_baseline_at": _iso(baseline_epoch),
        "claimed_at": None,
        "session_created_at": _iso(session_epoch),
        "task_started_at": _iso(started_epoch),
        "completed_at": _iso(completed_epoch),
        "queue_wait_seconds": queue_wait,
        "exec_seconds": exec_seconds,
        "total_seconds": total_seconds,
        "enqueued_to_session_seconds": enqueued_to_session,
        "estimated": estimated,
        "sources": {
            "enqueued_at": "agent_tasks.created_at" if parse_epoch(created_at) is not None
            else ("events.started_at" if enqueued_epoch is not None else "missing"),
            "queue_baseline_at": ("events.started_at" if _baseline_estimated
                                  else "max(created_at, serial_wait_since)")
            if baseline_epoch is not None else "missing",
            "claimed_at": "not_instrumented",
            "session_created_at": "task_messages.min(created_at)" if session_epoch is not None
            else "missing",
            "task_started_at": "agent_tasks.started_at" if parse_epoch(task_started_at) is not None
            else ("completed_at-duration" if started_epoch is not None else "missing"),
        },
    }
