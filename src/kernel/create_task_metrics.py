from __future__ import annotations

import os
import re
import threading
import time
from typing import Any

from src.kernel.config import log
from src.kernel.env_values import env_float, env_int

FAILED_TOTAL_METRIC = "grape_create_task_failed_total"
CONSECUTIVE_METRIC = "grape_create_task_consecutive_failures"

FAIL_REASONS = (
    "insert_failed", "enqueue_failed", "prompt_failed", "task_env_inject_failed",
    "fail_event_write_failed", "unknown",
)

ALERT_THRESHOLD_ENV = "GRAPE_CREATE_TASK_FAIL_ALERT_THRESHOLD"
DEFAULT_ALERT_THRESHOLD = 5
ALERT_MAX_THRESHOLD_ENV = "GRAPE_CREATE_TASK_FAIL_ALERT_MAX_THRESHOLD"
_MAX_THRESHOLD = 1000

_SECRET_PATTERNS = (
    re.compile(r"\btk_[A-Za-z0-9._-]+"),
    re.compile(r"\b(?:AK|SK|ak|sk)[=: ]+[A-Za-z0-9/+=._-]{8,}"),
    re.compile(r"(?i)bearer\s+[A-Za-z0-9._-]+"),
    re.compile(r"\bgrape_[A-Za-z0-9._-]{8,}"),
)

_LOCK = threading.Lock()
_STREAK_WINDOW_ENV = "GRAPE_CREATE_TASK_STREAK_WINDOW_SECONDS"
_STREAK_WINDOW_S = 3600.0
_STREAK_STATE_CAP = 4096
_STREAK_STATE_CAP_ENV = "GRAPE_CREATE_TASK_STREAK_STATE_CAP"
_STREAKS: dict[str, tuple[int, float]] = {}
_INSTALLS: list[dict] = []


def install(registry: Any) -> bool:
    with _LOCK:
        if any(inst["registry"] is registry for inst in _INSTALLS):
            return False
        try:
            from prometheus_client import Counter, Gauge

            _inst = {
                "registry": registry,
                "failed": Counter(
                    FAILED_TOTAL_METRIC,
                    "agent_tasks create/enqueue failures by enum reason "
                    "(insert_failed/enqueue_failed/prompt_failed/"
                    "task_env_inject_failed/fail_event_write_failed/unknown).",
                    ["reason"],
                    registry=registry,
                ),
                "consecutive": Gauge(
                    CONSECUTIVE_METRIC,
                    "Consecutive agent_tasks create/enqueue failures per repo "
                    "(reset on success).",
                    ["repo_key"],
                    registry=registry,
                ),
            }
        except ValueError:
            return False
        _INSTALLS.append(_inst)
        return True


def _norm_reason(reason) -> str:
    r = (reason or "").strip().lower()
    return r if r in FAIL_REASONS else "unknown"


def redact_summary(detail, limit: int = 200) -> str:
    text = str(detail or "").strip()
    for pat in _SECRET_PATTERNS:
        text = pat.sub("[REDACTED]", text)
    if limit > 0 and len(text) > limit:
        text = text[: max(0, limit - 1)] + "…"
    return text


def alert_threshold() -> int:
    return max(1, min(_max_threshold(),
                      env_int(ALERT_THRESHOLD_ENV, DEFAULT_ALERT_THRESHOLD)))


def _max_threshold() -> int:
    return env_int(ALERT_MAX_THRESHOLD_ENV, _MAX_THRESHOLD, minimum=1)


def _streak_window_s() -> float:
    return env_float(_STREAK_WINDOW_ENV, _STREAK_WINDOW_S, minimum=1.0)


def _streak_state_cap() -> int:
    return env_int(_STREAK_STATE_CAP_ENV, _STREAK_STATE_CAP, minimum=16)


def _streak_key(repo_key) -> str:
    return str(repo_key or "").strip() or "unknown"


def observe_failure(reason, repo_key: str = "", threshold: int | None = None) -> dict:
    r = _norm_reason(reason)
    key = _streak_key(repo_key)
    thr = alert_threshold() if threshold is None else max(1, int(threshold))
    now = time.monotonic()
    window = _streak_window_s()
    with _LOCK:
        for inst in _INSTALLS:
            try:
                inst["failed"].labels(reason=r).inc()
            except Exception as e:
                log.debug(f"create_task_metrics: failed counter inc skipped: {e}")
        prev_n, prev_ts = _STREAKS.get(key, (0, now))
        n = prev_n + 1 if now - prev_ts <= window else 1
        _STREAKS[key] = (n, now)
        cap = _streak_state_cap()
        if len(_STREAKS) > cap:
            for stale in [k for k, (_c, ts) in _STREAKS.items()
                          if now - ts > window]:
                _STREAKS.pop(stale, None)
            if len(_STREAKS) > cap:
                for oldest in sorted(_STREAKS, key=lambda _k: _STREAKS[_k][1])[
                        : len(_STREAKS) - cap]:
                    _STREAKS.pop(oldest, None)
        for inst in _INSTALLS:
            try:
                inst["consecutive"].labels(repo_key=key).set(n)
            except Exception as e:
                log.debug(f"create_task_metrics: consecutive gauge set skipped: {e}")
    return {"reason": r, "consecutive": n, "threshold": thr, "alert": n >= thr}


def observe_success(repo_key: str = "") -> None:
    key = _streak_key(repo_key)
    with _LOCK:
        _STREAKS[key] = (0, time.monotonic())
        for inst in _INSTALLS:
            try:
                inst["consecutive"].labels(repo_key=key).set(0)
            except Exception as e:
                log.debug(f"create_task_metrics: consecutive gauge reset skipped: {e}")


def consecutive_failures(repo_key: str = "") -> int:
    with _LOCK:
        n, ts = _STREAKS.get(_streak_key(repo_key), (0, 0.0))
        if time.monotonic() - ts > _streak_window_s():
            return 0
        return n


def reset_streaks() -> None:
    with _LOCK:
        _STREAKS.clear()
        for inst in _INSTALLS:
            try:
                inst["consecutive"].clear()
            except Exception as e:
                log.debug(f"create_task_metrics: consecutive gauge clear skipped: {e}")
