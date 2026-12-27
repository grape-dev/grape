from __future__ import annotations

import os
from datetime import datetime, timezone

from src.kernel.env_values import env_int
from src.kernel.sandbox_states import LIVE_SANDBOX_STATES
from src.kernel.task_states import TERMINAL_TASK_STATUSES

TERMINAL_TASK_STATES = frozenset(TERMINAL_TASK_STATUSES)

DESYNC_TASK_STATES = frozenset({"dispatched", "running"})
LIVE_TASK_STATES = DESYNC_TASK_STATES

_ACK_STATUSES = frozenset({"ok", "completed", "failed"})


ORPHAN_WINDOW_MIN_S = 60

_SWEEPER_INTERVAL_ENV = "SWEEPER_INTERVAL_SECONDS"
_DEFAULT_SWEEPER_INTERVAL_S = 900
DEFAULT_ORPHAN_WINDOW_S = 2 * _DEFAULT_SWEEPER_INTERVAL_S


def _derived_orphan_window_s() -> int:
    try:
        _iv = int(os.environ.get(_SWEEPER_INTERVAL_ENV, "")
                  or _DEFAULT_SWEEPER_INTERVAL_S)
    except (TypeError, ValueError):
        _iv = _DEFAULT_SWEEPER_INTERVAL_S
    return max(_DEFAULT_SWEEPER_INTERVAL_S, 2 * _iv)


def orphan_window_s() -> int:
    _default = _derived_orphan_window_s()
    try:
        return max(ORPHAN_WINDOW_MIN_S,
                   int(os.environ.get("CLOUD_SANDBOX_ORPHAN_WINDOW_S",
                                      str(_default))))
    except (TypeError, ValueError):
        return max(ORPHAN_WINDOW_MIN_S, _default)


DEFAULT_TERMINAL_LOOKBACK_S = 86400

TERMINAL_LOOKBACK_MIN_S = 600


def terminal_lookback_s() -> int:
    try:
        return max(TERMINAL_LOOKBACK_MIN_S,
                   int(os.environ.get("CLOUD_SANDBOX_ORPHAN_LOOKBACK_S",
                                       str(DEFAULT_TERMINAL_LOOKBACK_S))))
    except (TypeError, ValueError):
        return DEFAULT_TERMINAL_LOOKBACK_S


def terminal_ack_ok(data) -> bool:
    if data is None or not isinstance(data, dict):
        return False
    if not data:
        return True
    status = str(data.get("status") or "").strip().lower()
    if not status:
        return True
    return status in _ACK_STATUSES


def _parse_iso(value) -> datetime | None:
    txt = str(value or "").strip()
    if not txt:
        return None
    try:
        dt = datetime.fromisoformat(txt.replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _refresh_stale(last_refresh_at, now_iso, window_s) -> bool:
    try:
        window = max(1, int(window_s or DEFAULT_ORPHAN_WINDOW_S))
    except (TypeError, ValueError):
        window = DEFAULT_ORPHAN_WINDOW_S
    refresh = _parse_iso(last_refresh_at)
    if refresh is None:
        return True
    now_dt = _parse_iso(now_iso) or datetime.now(timezone.utc)
    return (now_dt - refresh).total_seconds() >= window


def sandbox_orphan_reason(*, state, task_status, last_refresh_at, now_iso,
                          window_s: int | None = None) -> str:
    st = str(state or "").strip().lower()
    if st not in LIVE_SANDBOX_STATES:
        return ""
    task = str(task_status or "").strip().lower()
    terminal = task in TERMINAL_TASK_STATES
    missing = task == ""
    if not (terminal or missing):
        return ""
    if not _refresh_stale(last_refresh_at, now_iso,
                          window_s if window_s is not None else orphan_window_s()):
        return ""
    return f"task_{'terminal' if terminal else 'missing'}+stale_refresh"


DEFAULT_DESYNC_GRACE_S = 120
DESYNC_GRACE_MIN_S = 30


def desync_grace_min_s() -> int:
    return env_int("CLOUD_SANDBOX_DESYNC_GRACE_MIN_S", DESYNC_GRACE_MIN_S, minimum=1)


def desync_grace_s(window_s: int | None = None) -> int:
    value = env_int("CLOUD_SANDBOX_DESYNC_GRACE_S",
                    DEFAULT_DESYNC_GRACE_S, minimum=1)
    floor = desync_grace_min_s()
    value = max(floor, value)
    if window_s is not None:
        try:
            value = min(value, max(floor, int(window_s)))
        except (TypeError, ValueError):
            return value
    return value


def desync_grace_ok(*, last_refresh_at, last_activity_at, now_iso,
                    grace_s: int | None = None) -> bool:
    grace = desync_grace_s() if grace_s is None else max(1, int(grace_s))
    return (_refresh_stale(last_refresh_at, now_iso, grace)
            and _refresh_stale(last_activity_at, now_iso, grace))


def stale_running_orphan_reason(*, task_status, last_refresh_at, last_activity_at,
                                now_iso, window_s: int | None = None) -> str:
    task = str(task_status or "").strip().lower()
    if task not in LIVE_TASK_STATES:
        return ""
    _w = window_s if window_s is not None else orphan_window_s()
    if not _refresh_stale(last_refresh_at, now_iso, _w):
        return ""
    if not _refresh_stale(last_activity_at, now_iso, _w):
        return ""
    return "task_running+stale_refresh+stale_activity"
