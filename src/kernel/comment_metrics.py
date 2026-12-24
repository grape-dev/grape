from __future__ import annotations

import os
import re
import threading
from typing import Any

FAIL_REASONS = ("non_numeric_ident", "http_4xx", "http_5xx", "network", "unknown")

FAILED_TOTAL_METRIC = "grape_comment_post_failed_total"
SKIPPED_TOTAL_METRIC = "grape_comment_post_skipped_total"
CONSECUTIVE_METRIC = "grape_comment_post_consecutive_failures"

ALERT_THRESHOLD_ENV = "GRAPE_COMMENT_POST_FAIL_ALERT_THRESHOLD"
DEFAULT_ALERT_THRESHOLD = 5
_MAX_THRESHOLD = 1000

_STATUS_RE = re.compile(r"(?:status_code['\"]?\s*[:=]\s*|\bHTTP[ /])(\d{3})", re.I)
_NETWORK_HINTS = ("timeout", "timed out", "connection", "econnrefused", "econnreset",
                  "socket", "network is unreachable", "temporary failure in name resolution")

_LOCK = threading.Lock()
_INSTALLS: list[dict] = []
_STREAKS: dict[str, int] = {}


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
                    "Result comment post failures by enum reason (non_numeric_ident/"
                    "http_4xx/http_5xx/network/unknown).",
                    ["reason"],
                    registry=registry,
                ),
                "skipped": Counter(
                    SKIPPED_TOTAL_METRIC,
                    "Result comment posts skipped before any VCS request by enum reason.",
                    ["reason"],
                    registry=registry,
                ),
                "consecutive": Gauge(
                    CONSECUTIVE_METRIC,
                    "Consecutive result comment post failures per repo (reset on success).",
                    ["repo_key"],
                    registry=registry,
                ),
            }
        except ValueError:
            return False
        _INSTALLS.append(_inst)
        return True


def classify_failure(detail) -> str:
    text = "" if detail is None else str(detail)
    m = _STATUS_RE.search(text)
    if m:
        code = int(m.group(1))
        if 400 <= code < 500:
            return "http_4xx"
        if 500 <= code < 600:
            return "http_5xx"
    low = text.lower()
    if any(h in low for h in _NETWORK_HINTS):
        return "network"
    return "unknown"


def _norm_reason(reason) -> str:
    r = (reason or "").strip().lower()
    return r if r in FAIL_REASONS else "unknown"


def alert_threshold() -> int:
    raw = os.environ.get(ALERT_THRESHOLD_ENV)
    if raw is None or str(raw).strip() == "":
        return DEFAULT_ALERT_THRESHOLD
    try:
        v = int(str(raw).strip())
    except (TypeError, ValueError):
        return DEFAULT_ALERT_THRESHOLD
    return max(1, min(_MAX_THRESHOLD, v))


def _streak_key(repo_key: str) -> str:
    return str(repo_key or "").strip() or "unknown"


def observe_failure(reason, repo_key: str = "", threshold: int | None = None) -> dict:
    r = _norm_reason(reason)
    key = _streak_key(repo_key)
    thr = alert_threshold() if threshold is None else max(1, int(threshold))
    with _LOCK:
        for inst in _INSTALLS:
            inst["failed"].labels(reason=r).inc()
        n = _STREAKS.get(key, 0) + 1
        _STREAKS[key] = n
        for inst in _INSTALLS:
            inst["consecutive"].labels(repo_key=key).set(n)
    return {"reason": r, "consecutive": n, "threshold": thr, "alert": n >= thr}


def observe_delivered(repo_key: str = "") -> None:
    key = _streak_key(repo_key)
    with _LOCK:
        _STREAKS[key] = 0
        for inst in _INSTALLS:
            inst["consecutive"].labels(repo_key=key).set(0)


def observe_skipped(reason, repo_key: str = "") -> str:
    r = _norm_reason(reason)
    with _LOCK:
        for inst in _INSTALLS:
            inst["skipped"].labels(reason=r).inc()
    return r


def consecutive_failures(repo_key: str = "") -> int:
    with _LOCK:
        return _STREAKS.get(_streak_key(repo_key), 0)


def reset_streaks() -> None:
    with _LOCK:
        _STREAKS.clear()
        for inst in _INSTALLS:
            try:
                inst["consecutive"].clear()
            except Exception as _e:
                from src.kernel.config import log as _log
                _log.debug(f"comment_metrics.reset_streaks: gauge clear skipped: {_e}")
