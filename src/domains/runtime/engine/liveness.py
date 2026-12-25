import os
import time

from src.kernel.config import log
from src.domains.runtime.engine.no_progress_policy import (
    DEFAULT_NO_PROGRESS_TIMEOUT_SEC as _BASE_NO_PROGRESS_TIMEOUT_SEC,
    REASONING_ALIASES,
)

_DEFAULT_PENDING_STREAM_ACTIVE_WINDOW_SECONDS = 600


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        value = int(float(str(raw).strip()))
    except Exception:
        log.warning(f"{name}={raw!r} 不是合法整数，回落默认 {default}")
        return default
    if value <= 0:
        log.warning(f"{name}={value} 非正数，回落默认 {default}")
        return default
    return value


PENDING_STREAM_ACTIVE_WINDOW_SECONDS = _env_int(
    "PENDING_STREAM_ACTIVE_WINDOW_SECONDS", _DEFAULT_PENDING_STREAM_ACTIVE_WINDOW_SECONDS)

_PENDING_STREAM_ACTIVE_WINDOW_SECONDS = PENDING_STREAM_ACTIVE_WINDOW_SECONDS



_DEFAULT_HEARTBEAT_STALL_SECONDS = 600
_DEFAULT_PROGRESS_STALL_SECONDS = int(_BASE_NO_PROGRESS_TIMEOUT_SEC)


def default_progress_stall_seconds() -> int:
    return _DEFAULT_PROGRESS_STALL_SECONDS


def heartbeat_stall_window_seconds() -> int:
    return _env_int("LIVENESS_HEARTBEAT_STALL_SECONDS",
                    _DEFAULT_HEARTBEAT_STALL_SECONDS)


def progress_stall_window_seconds() -> int:
    return _env_int("LIVENESS_PROGRESS_STALL_SECONDS",
                    _DEFAULT_PROGRESS_STALL_SECONDS)


def stall_verdict(*, now_epoch, last_heartbeat_epoch=None, last_progress_epoch=None,
                  heartbeat_window=None, progress_window=None,
                  permission_blocked=False, terminal=False,
                  last_activity_epoch=None, last_reasoning_epoch=None,
                  since_epoch=None, exemption_max_seconds=None,
                  tool_open_since=None) -> dict:
    from src.domains.runtime.engine.finish_reason import (
        FINISH_STALLED, FINISH_BLOCKED_PERMISSION,
    )
    hb_win = float(heartbeat_window if heartbeat_window is not None
                   else heartbeat_stall_window_seconds())
    pg_win = float(progress_window if progress_window is not None
                   else progress_stall_window_seconds())
    out = {"stalled": False, "finish_reason": "", "terminal": bool(terminal),
           "stall_reason": "", "heartbeat_age": None, "progress_age": None,
           "progress_verdict": "", "stall_kind": ""}
    if terminal:
        return out

    now = float(now_epoch)
    hb_age = None if last_heartbeat_epoch is None else max(0.0, now - float(last_heartbeat_epoch))
    pg_age = None if last_progress_epoch is None else max(0.0, now - float(last_progress_epoch))
    out["heartbeat_age"] = hb_age
    out["progress_age"] = pg_age

    if hb_age is None and pg_age is None:
        out["stall_reason"] = "unknown"
        return out

    prog = classify_progress(
        now_epoch=now, since_epoch=since_epoch, threshold=pg_win,
        last_activity_at=last_activity_epoch,
        last_reasoning_at=last_reasoning_epoch,
        last_effective_progress_at=last_progress_epoch,
        exemption_max_seconds=exemption_max_seconds,
        tool_open_since=tool_open_since)
    out["progress_verdict"] = prog["progress_verdict"]
    if prog["progress_verdict"] == PROGRESS_VERDICT_STALLED:
        out["stall_kind"] = prog["stall_kind"]

    reasons = []
    if hb_age is not None and hb_age >= hb_win:
        reasons.append("heartbeat_missing")
    if prog["progress_verdict"] == PROGRESS_VERDICT_STALLED:
        reasons.append("no_progress")
    if not reasons:
        return out

    out["stalled"] = True
    out["stall_reason"] = "+".join(reasons)
    out["finish_reason"] = (FINISH_BLOCKED_PERMISSION if permission_blocked
                            else FINISH_STALLED)
    return out



REASONING_EVENT_TYPES = REASONING_ALIASES

TOOL_USE_EVENT_TYPES = frozenset({"tool_use"})
TOOL_RESULT_EVENT_TYPES = frozenset({"tool_result", "tool_finish"})
TOOL_CALL_EVENT_TYPES = TOOL_USE_EVENT_TYPES | TOOL_RESULT_EVENT_TYPES

MESSAGE_EVENT_TYPES = frozenset({"text"})

EFFECTIVE_PROGRESS_EVENT_TYPES = TOOL_CALL_EVENT_TYPES | MESSAGE_EVENT_TYPES

KNOWN_EVENT_TYPES = EFFECTIVE_PROGRESS_EVENT_TYPES | REASONING_EVENT_TYPES | frozenset({
    "step_start", "step_finish", "usage", "session", "raw", "error", "task:retry",
    "api_call", "api_response", "done", "other", "heartbeat",
})

PROGRESS_VERDICT_PROGRESS = "progress"
PROGRESS_VERDICT_REASONING_IDLE = "reasoning_idle"
PROGRESS_VERDICT_TOOL_RUNNING = "tool_running"
PROGRESS_VERDICT_STALLED = "stalled"

STALL_STREAM_SILENT = "stream_silent"
STALL_REASONING_EXHAUSTED = "reasoning_idle_exhausted"
STALL_ENGINE_IDLE = "engine_heartbeat_without_progress"
STALL_NO_DATA = "no_progress_data"

DIAGNOSTIC_FIELD_NAMES = (
    "progress_verdict",
    "stall_kind",
    "last_activity_sec",
    "last_tool_call_sec",
    "last_reasoning_sec",
    "last_effective_progress_sec",
    "progress_window_sec",
    "reasoning_exemption_max_sec",
    "reasoning_active",
    "last_tool_open_sec",
    "tool_in_flight_max_sec",
)

_REASONING_EXEMPTION_MAX_FACTOR = 3

TOOL_IN_FLIGHT_MAX_FACTOR = 4


def reasoning_exemption_max(threshold_seconds: float) -> float:
    try:
        base = float(threshold_seconds)
    except (TypeError, ValueError):
        base = float(progress_stall_window_seconds())
    if base <= 0:
        base = float(progress_stall_window_seconds())
    _env_cap = _env_int("NO_PROGRESS_REASONING_EXEMPTION_MAX_SECONDS",
                        int(base * _REASONING_EXEMPTION_MAX_FACTOR))
    return float(max(_env_cap, base))


def tool_in_flight_max(threshold_seconds: float) -> float:
    try:
        base = float(threshold_seconds)
    except (TypeError, ValueError):
        base = float(progress_stall_window_seconds())
    if base <= 0:
        base = float(progress_stall_window_seconds())
    _env_cap = _env_int("NO_PROGRESS_TOOL_IN_FLIGHT_MAX_SECONDS",
                        int(base * TOOL_IN_FLIGHT_MAX_FACTOR))
    return float(max(_env_cap, base))


_DEFAULT_ENFORCE_MAX_SECONDS = 1800


def enforcement_max_seconds(threshold) -> float:
    try:
        base = float(threshold)
    except (TypeError, ValueError):
        base = float(progress_stall_window_seconds())
    if base <= 0:
        base = float(progress_stall_window_seconds())
    _env_cap = _env_int("NO_PROGRESS_ENFORCE_MAX_SECONDS",
                        int(max(base, float(_DEFAULT_ENFORCE_MAX_SECONDS))))
    return float(max(_env_cap, base))


ENFORCE_TRIGGER_MAX_SECONDS = "enforce_max_seconds"


def enforcement_due(*, now_epoch, since_epoch=None, threshold=None,
                    last_activity_at=None, last_tool_call_at=None,
                    last_reasoning_at=None, last_effective_progress_at=None,
                    tool_open_since=None, exemption_max_seconds=None,
                    enforce_floor_seconds=None) -> dict:
    prog = classify_progress(
        now_epoch=now_epoch, since_epoch=since_epoch, threshold=threshold,
        last_activity_at=last_activity_at,
        last_tool_call_at=last_tool_call_at,
        last_reasoning_at=last_reasoning_at,
        last_effective_progress_at=last_effective_progress_at,
        tool_open_since=tool_open_since,
        exemption_max_seconds=exemption_max_seconds)
    _floor = (prog["progress_window_sec"] if enforce_floor_seconds is None
              else enforce_floor_seconds)
    _ceiling = enforcement_max_seconds(_floor)
    out = dict(prog)
    out.update({"due": False, "trigger": "", "enforce_max_sec": _ceiling})
    if prog["progress_verdict"] != PROGRESS_VERDICT_STALLED:
        return out
    _eff = prog["last_effective_progress_sec"]
    if _eff is not None and float(_eff) >= _ceiling:
        out["due"] = True
        out["trigger"] = ENFORCE_TRIGGER_MAX_SECONDS
    return out


def classify_event(evt_type: str) -> str:
    _t = str(evt_type or "").strip().lower()
    if _t in TOOL_CALL_EVENT_TYPES:
        return "tool_call"
    if _t in MESSAGE_EVENT_TYPES:
        return "progress"
    if _t in REASONING_EVENT_TYPES:
        return "reasoning"
    if _t in KNOWN_EVENT_TYPES:
        return "activity"
    return "unknown"


def stream_active(age_seconds, window_seconds=None) -> bool:
    if age_seconds is None:
        return False
    _w = float(window_seconds) if window_seconds is not None else float(
        PENDING_STREAM_ACTIVE_WINDOW_SECONDS)
    try:
        return float(age_seconds) < _w
    except (TypeError, ValueError):
        return False


def _age(now_epoch: float, ts) -> float | None:
    if ts is None:
        return None
    try:
        return max(float(now_epoch) - float(ts), 0.0)
    except (TypeError, ValueError):
        return None


def classify_progress(*, now_epoch=None, since_epoch=None, threshold=None,
                      last_activity_at=None, last_tool_call_at=None,
                      last_reasoning_at=None, last_effective_progress_at=None,
                      exemption_max_seconds=None, tool_open_since=None) -> dict:
    _now = float(now_epoch) if now_epoch is not None else time.time()
    _thr = float(threshold) if threshold is not None else float(
        progress_stall_window_seconds())
    if _thr <= 0:
        _thr = float(progress_stall_window_seconds())
    _cap = float(exemption_max_seconds) if exemption_max_seconds is not None else \
        reasoning_exemption_max(_thr)
    _tool_cap = tool_in_flight_max(_thr)

    activity_age = _age(_now, last_activity_at)
    tool_age = _age(_now, last_tool_call_at)
    reasoning_age = _age(_now, last_reasoning_at)
    progress_age = _age(_now, last_effective_progress_at)
    open_age = _age(_now, tool_open_since)

    if progress_age is None:
        effective_age = _age(_now, since_epoch)
    else:
        effective_age = progress_age

    reasoning_active = stream_active(reasoning_age, _thr)

    if effective_age is None:
        verdict, kind = PROGRESS_VERDICT_STALLED, STALL_NO_DATA
    elif effective_age < _thr:
        verdict, kind = PROGRESS_VERDICT_PROGRESS, ""
    elif open_age is not None and open_age < _tool_cap:
        verdict, kind = PROGRESS_VERDICT_TOOL_RUNNING, "tool_in_flight"
    elif reasoning_active and effective_age < _cap:
        verdict, kind = PROGRESS_VERDICT_REASONING_IDLE, "reasoning_exempted"
    elif reasoning_active:
        verdict, kind = PROGRESS_VERDICT_STALLED, STALL_REASONING_EXHAUSTED
    elif not stream_active(activity_age, _thr):
        verdict, kind = PROGRESS_VERDICT_STALLED, STALL_STREAM_SILENT
    else:
        verdict, kind = PROGRESS_VERDICT_STALLED, STALL_ENGINE_IDLE

    return {
        "progress_verdict": verdict,
        "stall_kind": kind,
        "last_activity_sec": None if activity_age is None else round(activity_age),
        "last_tool_call_sec": None if tool_age is None else round(tool_age),
        "last_reasoning_sec": None if reasoning_age is None else round(reasoning_age),
        "last_effective_progress_sec": None if effective_age is None else round(effective_age),
        "progress_window_sec": _thr,
        "reasoning_exemption_max_sec": round(_cap),
        "reasoning_active": bool(reasoning_active),
        "last_tool_open_sec": None if open_age is None else round(open_age),
        "tool_in_flight_max_sec": round(_tool_cap),
    }


def diagnostic_fields(result: dict) -> dict:
    _r = result or {}
    return {k: _r.get(k) for k in DIAGNOSTIC_FIELD_NAMES if k in _r}


class ProgressProbe:

    def __init__(self, label: str = "", window_seconds=None):
        self.label = str(label or "")
        self.window_seconds = float(
            window_seconds if window_seconds is not None else progress_stall_window_seconds())
        self.started_at = time.time()
        self.last_activity_at = None
        self.last_tool_call_at = None
        self.last_reasoning_at = None
        self.last_effective_progress_at = None
        self.tool_calls = 0
        self.events = 0
        self._last_reported_verdict = ""
        self._last_warn_at = 0.0

    def feed(self, evt_type: str, now=None) -> None:
        try:
            _now = float(now) if now is not None else time.time()
            _kind = classify_event(evt_type)
            self.events += 1
            if _kind == "unknown":
                return
            self.last_activity_at = _now
            if _kind == "tool_call":
                self.tool_calls += 1
                self.last_tool_call_at = _now
                self.last_effective_progress_at = _now
            elif _kind == "progress":
                self.last_effective_progress_at = _now
            elif _kind == "reasoning":
                self.last_reasoning_at = _now
        except Exception:
            return

    def snapshot(self, now=None) -> dict:
        _now = float(now) if now is not None else time.time()
        return classify_progress(
            now_epoch=_now, since_epoch=self.started_at, threshold=self.window_seconds,
            last_activity_at=self.last_activity_at,
            last_tool_call_at=self.last_tool_call_at,
            last_reasoning_at=self.last_reasoning_at,
            last_effective_progress_at=self.last_effective_progress_at,
        ) | {"tool_calls": self.tool_calls, "events": self.events}

    def check(self, now=None) -> dict | None:
        try:
            _now = float(now) if now is not None else time.time()
            _snap = self.snapshot(_now)
            _verdict = _snap.get("progress_verdict") or ""
            if _verdict == PROGRESS_VERDICT_PROGRESS:
                self._last_reported_verdict = _verdict
                return None
            if _verdict == self._last_reported_verdict and _now - self._last_warn_at < self.window_seconds:
                return None
            self._last_reported_verdict = _verdict
            self._last_warn_at = _now
            log.warning(
                f"[progress]{self.label} verdict={_verdict} kind={_snap.get('stall_kind')} "
                f"no_effective_progress={_snap.get('last_effective_progress_sec')}s "
                f"last_tool_call={_snap.get('last_tool_call_sec')}s "
                f"last_reasoning={_snap.get('last_reasoning_sec')}s "
                f"window={_snap.get('progress_window_sec')}s "
                f"exemption_max={_snap.get('reasoning_exemption_max_sec')}s "
                f"tool_calls={self.tool_calls} events={self.events}")
            return _snap
        except Exception:
            return None
