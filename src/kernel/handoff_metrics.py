from __future__ import annotations

import threading
from typing import Any

CHECK_RESULTS = ("ok", "not_required", "missing", "error")
ALERT_RESULTS = ("sent", "deferred", "no_channel", "failed")
COMPENSATE_RESULTS = ("compensated", "idempotent", "disabled", "failed",
                      "skipped", "no_identity")
RATE_LIMIT_RESULTS = ("admitted", "queued")
DISPATCH_CANCEL_RESULTS = ("cancelled",)
RESUME_RESULTS = ("started", "intermediate_limit", "session_busy",
                  "handoff_ok", "requeue_failed", "status_not_active",
                  "no_session", "engine_no_resume", "skipped")

CHECK_TOTAL_METRIC = "grape_task_handoff_total"
ALERT_TOTAL_METRIC = "grape_handoff_alert_total"
COMPENSATE_TOTAL_METRIC = "grape_completed_no_handoff_total"
RATE_LIMIT_TOTAL_METRIC = "grape_a2a_dispatch_rate_limit_total"
DISPATCH_CANCEL_TOTAL_METRIC = "grape_a2a_dispatch_cancel_total"
RESUME_TOTAL_METRIC = "grape_task_handoff_resume_total"

_LOCK = threading.Lock()
_INSTALLS: list[dict] = []


def install(registry: Any) -> bool:
    with _LOCK:
        if any(inst["registry"] is registry for inst in _INSTALLS):
            return False
        try:
            from prometheus_client import Counter

            _inst = {
                "registry": registry,
                "check": Counter(
                    CHECK_TOTAL_METRIC,
                    "Task self-report handoff verdicts by enum result "
                    "(ok/not_required/missing/error).",
                    ["result"],
                    registry=registry,
                ),
                "alert": Counter(
                    ALERT_TOTAL_METRIC,
                    "Handoff anomaly alert deliveries by enum result "
                    "(sent/deferred/no_channel/failed).",
                    ["result"],
                    registry=registry,
                ),
                "compensate": Counter(
                    COMPENSATE_TOTAL_METRIC,
                    "Completed-without-handoff outcomes by enum result "
                    "(compensated/idempotent/disabled/failed/skipped/no_identity).",
                    ["result"],
                    registry=registry,
                ),
                "rate_limit": Counter(
                    RATE_LIMIT_TOTAL_METRIC,
                    "A2A outbound dispatch admissions by enum result "
                    "(admitted/queued).",
                    ["result"],
                    registry=registry,
                ),
                "dispatch_cancel": Counter(
                    DISPATCH_CANCEL_TOTAL_METRIC,
                    "A2A downstream dispatch cancellations by enum result "
                    "(cancelled).",
                    ["result"],
                    registry=registry,
                ),
                "resume": Counter(
                    RESUME_TOTAL_METRIC,
                    "Handoff resume outcomes by enum result "
                    "(started/intermediate_limit/session_busy/handoff_ok/"
                    "requeue_failed/status_not_active/no_session/"
                    "engine_no_resume/skipped).",
                    ["result"],
                    registry=registry,
                ),
            }
        except ValueError:
            return False
        _INSTALLS.append(_inst)
        return True


def _norm(value, allowed: tuple[str, ...]) -> str:
    v = (value or "").strip().lower()
    return v if v in allowed else allowed[-1]


def observe_check(result) -> str:
    r = _norm(result, CHECK_RESULTS)
    with _LOCK:
        for inst in _INSTALLS:
            inst["check"].labels(result=r).inc()
    return r


def observe_alert(result) -> str:
    r = _norm(result, ALERT_RESULTS)
    with _LOCK:
        for inst in _INSTALLS:
            inst["alert"].labels(result=r).inc()
    return r


def observe_compensation(result) -> str:
    r = _norm(result, COMPENSATE_RESULTS)
    with _LOCK:
        for inst in _INSTALLS:
            inst["compensate"].labels(result=r).inc()
    return r


def observe_rate_limit(result) -> str:
    r = _norm(result, RATE_LIMIT_RESULTS)
    with _LOCK:
        for inst in _INSTALLS:
            inst["rate_limit"].labels(result=r).inc()
    return r


def observe_dispatch_cancel(result) -> str:
    r = _norm(result, DISPATCH_CANCEL_RESULTS)
    with _LOCK:
        for inst in _INSTALLS:
            inst["dispatch_cancel"].labels(result=r).inc()
    return r


def observe_resume(result) -> str:
    r = _norm(result, RESUME_RESULTS)
    with _LOCK:
        for inst in _INSTALLS:
            inst["resume"].labels(result=r).inc()
    return r
