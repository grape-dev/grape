from __future__ import annotations

import os
import threading
import time
from collections import deque
from typing import Any

BRANCHES = ("target", "anchor", "title", "related")
OTHER_BRANCH = "other"

BLOCKED_TOTAL_METRIC = "grape_release_guard_blocked_total"

FAIL_OPEN_TOTAL_METRIC = "grape_release_guard_fail_open_total"
FAIL_OPEN_BACKENDS = ("mysql", "sqlite", "unknown")

ALERT_THRESHOLD_ENV = "GRAPE_RELEASE_GUARD_ALERT_THRESHOLD"
DEFAULT_ALERT_THRESHOLD = 20


def _env_window_seconds() -> float:
    try:
        v = float(os.environ.get("GRAPE_RELEASE_GUARD_ALERT_WINDOW_S", "900") or 900)
        return v if v > 0 else 900.0
    except (TypeError, ValueError):
        return 900.0


DEFAULT_WINDOW_SECONDS = _env_window_seconds()
_MAX_THRESHOLD = 100000

_ALERT_LOG_TAG = "RELEASE_GUARD_ALERT"

_LOCK = threading.Lock()
_INSTALLS: list[dict] = []
_WINDOW: deque = deque()
_BRANCH_WINDOW: dict[str, int] = {}
_FAIL_OPEN_COUNTS: dict[str, int] = {}
_KEY_WINDOWS: dict[tuple[str, str], dict] = {}


def _operation_key(operation_kind: str, operation: str) -> str:
    kind = (operation_kind or "").strip()
    if kind:
        return kind
    text = (operation or "").strip()
    head = text.split("#", 1)[0].strip() if text else ""
    return "_".join(head.split()) if head else ""


def install(registry: Any) -> bool:
    with _LOCK:
        if any(inst["registry"] is registry for inst in _INSTALLS):
            return False
        try:
            from prometheus_client import Counter

            _inst = {
                "registry": registry,
                "blocked": Counter(
                    BLOCKED_TOTAL_METRIC,
                    "Pre-release issue consistency rejections by branch "
                    "(target/anchor/title/related).",
                    ["branch"],
                    registry=registry,
                ),
                "fail_open": Counter(
                    FAIL_OPEN_TOTAL_METRIC,
                    "Release guard task-issue lookup fail-open events by backend.",
                    ["backend"],
                    registry=registry,
                ),
            }
        except ValueError:
            return False
        _INSTALLS.append(_inst)
        return True


def _norm_branch(branch) -> str:
    b = (branch or "").strip().lower()
    return b if b in BRANCHES else OTHER_BRANCH


def _norm_fail_open_backend(backend) -> str:
    b = (backend or "").strip().lower()
    return b if b in FAIL_OPEN_BACKENDS else "unknown"


def observe_fail_open(backend) -> int:
    b = _norm_fail_open_backend(backend)
    with _LOCK:
        _FAIL_OPEN_COUNTS[b] = _FAIL_OPEN_COUNTS.get(b, 0) + 1
        n = _FAIL_OPEN_COUNTS[b]
        for inst in _INSTALLS:
            inst["fail_open"].labels(backend=b).inc()
    return n


def fail_open_count(backend=None) -> int:
    with _LOCK:
        if backend is None:
            return sum(_FAIL_OPEN_COUNTS.values())
        return _FAIL_OPEN_COUNTS.get(_norm_fail_open_backend(backend), 0)


def alert_threshold() -> int:
    raw = os.environ.get(ALERT_THRESHOLD_ENV)
    if raw is None or str(raw).strip() == "":
        return DEFAULT_ALERT_THRESHOLD
    try:
        v = int(str(raw).strip())
    except (TypeError, ValueError):
        return DEFAULT_ALERT_THRESHOLD
    return max(1, min(_MAX_THRESHOLD, v))


def _prune(now: float) -> None:
    while _WINDOW and now - _WINDOW[0] > DEFAULT_WINDOW_SECONDS:
        _WINDOW.popleft()


def observe_blocked(branch, operation: str = "", operation_kind: str = "",
                    target_ident: str = "", threshold: int | None = None) -> dict:
    b = _norm_branch(branch)
    op_key = _operation_key(operation_kind, operation)
    thr = alert_threshold() if threshold is None else max(1, int(threshold))
    now = time.monotonic()
    emitted = False
    with _LOCK:
        for inst in _INSTALLS:
            inst["blocked"].labels(branch=b).inc()
        _prune(now)
        _WINDOW.append(now)
        _BRANCH_WINDOW[b] = _BRANCH_WINDOW.get(b, 0) + 1
        bucket = _KEY_WINDOWS.setdefault((b, op_key), {"events": deque(), "alerted": False})
        events = bucket["events"]
        while events and now - events[0] > DEFAULT_WINDOW_SECONDS:
            events.popleft()
        if not events and bucket["alerted"]:
            bucket["alerted"] = False
        events.append(now)
        n = len(events)
        emitted = n > thr and not bucket["alerted"]
        if emitted:
            bucket["alerted"] = True
    result = {"branch": b, "operation_key": op_key, "window_count": n,
              "threshold": thr, "alert": emitted}
    if emitted:
        try:
            from src.kernel.config import log

            log.error(
                f"{_ALERT_LOG_TAG} release guard blocked {n} times in "
                f"{DEFAULT_WINDOW_SECONDS}s (threshold>{thr}) "
                f"branch={b} operation_key={op_key or '-'} "
                f"operation={operation or '-'} target_ident={target_ident or '-'} "
                f"window_count={n}"
            )
        except Exception:
            pass
    elif n > thr:
        try:
            from src.kernel.config import log

            log.info(
                f"{_ALERT_LOG_TAG} release guard blocked {n} times in "
                f"{DEFAULT_WINDOW_SECONDS}s (threshold>{thr}) "
                f"branch={b} operation_key={op_key or '-'} "
                f"operation={operation or '-'} target_ident={target_ident or '-'} "
                f"window_count={n} (deduped: alert already raised this window)"
            )
        except Exception:
            pass
    return result


def window_count(branch=None) -> int:
    now = time.monotonic()
    with _LOCK:
        _prune(now)
        if branch is None:
            return len(_WINDOW)
        return _BRANCH_WINDOW.get(_norm_branch(branch), 0)


def reset_window() -> None:
    with _LOCK:
        _WINDOW.clear()
        _BRANCH_WINDOW.clear()
        _KEY_WINDOWS.clear()
        _FAIL_OPEN_COUNTS.clear()


def reset_installs() -> None:
    with _LOCK:
        _INSTALLS.clear()
