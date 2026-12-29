from __future__ import annotations

import time
from collections import deque
from typing import Any

_CLIENT_REQUESTS: Any = None
_CLIENT_DURATION: Any = None
_WRITE_AMBIGUOUS: Any = None
_SELFTEST_FAILURES: Any = None
_SELFTEST_CONSECUTIVE: Any = None
_SELFTEST_FAILING: Any = None

_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10)

_WRITE_AMBIGUOUS_EVENTS: deque[tuple[float, str]] = deque()
_WRITE_AMBIGUOUS_WINDOW_SECONDS = 600.0
_WRITE_AMBIGUOUS_RETENTION_SECONDS = 7 * 86400.0
_WRITE_AMBIGUOUS_MAX_EVENTS = 5000


def install(registry: Any) -> None:
    global _CLIENT_REQUESTS, _CLIENT_DURATION, _WRITE_AMBIGUOUS
    global _SELFTEST_FAILURES, _SELFTEST_CONSECUTIVE, _SELFTEST_FAILING
    if _CLIENT_REQUESTS is not None:
        return
    try:
        from prometheus_client import Counter, Gauge, Histogram
    except ImportError:
        return

    try:
        _CLIENT_REQUESTS = Counter(
            "grape_gsb_client_requests_total",
            "Cross-domain calls issued through the GSB client.",
            ["target", "caller", "method", "status", "instance"],
            registry=registry,
        )
        _CLIENT_DURATION = Histogram(
            "grape_gsb_client_duration_seconds",
            "GSB client call duration.",
            ["target", "method", "status", "instance"],
            registry=registry,
            buckets=_BUCKETS,
        )
        _WRITE_AMBIGUOUS = Counter(
            "gsb_write_ambiguous_total",
            "Non-idempotent GSB writes whose read phase timed out (result undeterminable).",
            ["service", "path", "gsb_instance", "err", "method"],
            registry=registry,
        )
        _SELFTEST_FAILURES = Counter(
            "gsb_selftest_failures_total",
            "GSB selftest probe failures.",
            ["service", "method"],
            registry=registry,
        )
        _SELFTEST_CONSECUTIVE = Gauge(
            "gsb_selftest_consecutive_failures",
            "Consecutive GSB selftest rounds that failed for a service.",
            ["service"],
            registry=registry,
        )
        _SELFTEST_FAILING = Gauge(
            "gsb_selftest_failing",
            "GSB selftest currently failing for a service (1 = failing).",
            ["service"],
            registry=registry,
        )
    except ValueError:
        pass


def observe(
    target: str,
    caller: str,
    method: str,
    status: str,
    seconds: float,
    instance: str = "",
) -> None:
    if _CLIENT_REQUESTS is None or _CLIENT_DURATION is None:
        return
    _CLIENT_REQUESTS.labels(
        target=target, caller=caller, method=method, status=str(status), instance=instance
    ).inc()
    _CLIENT_DURATION.labels(
        target=target, method=method, status=str(status), instance=instance
    ).observe(seconds)


def observe_write_ambiguous(
    service: str, path: str, instance: str, err: str, method: str = "POST"
) -> None:
    now = time.time()
    _WRITE_AMBIGUOUS_EVENTS.append((now, instance))
    while len(_WRITE_AMBIGUOUS_EVENTS) > _WRITE_AMBIGUOUS_MAX_EVENTS:
        _WRITE_AMBIGUOUS_EVENTS.popleft()
    if _WRITE_AMBIGUOUS is None:
        return
    _WRITE_AMBIGUOUS.labels(
        service=service, path=path, gsb_instance=instance, err=err, method=method
    ).inc()


def observe_selftest_failure(service: str, method: str) -> None:
    if _SELFTEST_FAILURES is None:
        return
    _SELFTEST_FAILURES.labels(service=service, method=method).inc()


def set_selftest_consecutive(service: str, rounds: int) -> None:
    if _SELFTEST_CONSECUTIVE is None:
        return
    _SELFTEST_CONSECUTIVE.labels(service=service).set(float(rounds))


def set_selftest_failing(service: str, failing: bool) -> None:
    if _SELFTEST_FAILING is None:
        return
    _SELFTEST_FAILING.labels(service=service).set(1.0 if failing else 0.0)


def _prune_events(now: float) -> None:
    horizon = now - _WRITE_AMBIGUOUS_RETENTION_SECONDS
    while _WRITE_AMBIGUOUS_EVENTS and _WRITE_AMBIGUOUS_EVENTS[0][0] < horizon:
        _WRITE_AMBIGUOUS_EVENTS.popleft()


def write_ambiguous_snapshot(window_seconds: float | None = None) -> dict:
    span = float(window_seconds or _WRITE_AMBIGUOUS_WINDOW_SECONDS)
    now = time.time()
    _prune_events(now)
    cutoff = now - span
    by_instance: dict[str, int] = {}
    total = 0
    for ts, inst in list(_WRITE_AMBIGUOUS_EVENTS):
        if ts < cutoff:
            continue
        total += 1
        if inst:
            by_instance[inst] = by_instance.get(inst, 0) + 1
    return {"total": total, "instances": len(by_instance), "by_instance": by_instance}