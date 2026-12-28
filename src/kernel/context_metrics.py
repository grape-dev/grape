"""Installable Prometheus collectors for the ACI context engine.

Kernel holds the metric objects because domain code writes them without going
through the insight process; the insight observability registry calls
``install(registry)`` at startup. Before installation every observe call is a
no-op. Queue gauges are sampled at scrape time by the insight-side collector from
the mgmt-owned scheduling tables; publish, scan, evaluate and purge series are
event-driven counters and histograms.
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Any

log = logging.getLogger("devops-bot")

_LOCK = threading.Lock()
_INSTALLS: list[dict[str, Any]] = []

PUBLISH_TOTAL = "grape_context_publish_total"
PUBLISH_DURATION = "grape_context_publish_duration_seconds"
SCAN_TOTAL = "grape_context_due_scan_total"
EVALUATE_TOTAL = "grape_context_evaluate_total"
QUEUE_DEPTH = "grape_context_queue_depth"
QUEUE_OLDEST = "grape_context_queue_oldest_age_seconds"
PURGE_TOTAL = "grape_context_purge_total"

PUBLISH_OUTCOMES = ("ok", "conflict", "invalid", "denied")
SCAN_RESULTS = ("ok", "error")
EVALUATE_OUTCOMES = (
    "ready", "skipped", "missing", "fetch_failed", "extract_failed", "extract_unconfigured", "failed",
)
PURGE_RESULTS = ("ok", "failed")
QUEUES = ("job", "delivery")

_BUCKETS = (0.01, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60)


def install(registry: Any) -> bool:
    with _LOCK:
        if any(inst["registry"] is registry for inst in _INSTALLS):
            return False
        try:
            from prometheus_client import Counter, Gauge, Histogram
        except ImportError:
            return False
        try:
            publish_total = Counter(
                PUBLISH_TOTAL,
                "Context engine publish attempts by outcome.",
                ["outcome"],
                registry=registry,
            )
            publish_duration = Histogram(
                PUBLISH_DURATION,
                "Context engine publish transaction duration in seconds.",
                ["outcome"],
                registry=registry,
                buckets=_BUCKETS,
            )
            scan_total = Counter(
                SCAN_TOTAL,
                "Context scheduler due scan rounds by result.",
                ["result"],
                registry=registry,
            )
            evaluate_total = Counter(
                EVALUATE_TOTAL,
                "Context unit evaluations by outcome.",
                ["outcome"],
                registry=registry,
            )
            queue_depth = Gauge(
                QUEUE_DEPTH,
                "Context scheduling rows by queue and state.",
                ["queue", "state"],
                registry=registry,
            )
            queue_oldest = Gauge(
                QUEUE_OLDEST,
                "Age in seconds of the oldest context scheduling row by queue and state.",
                ["queue", "state"],
                registry=registry,
            )
            purge_total = Counter(
                PURGE_TOTAL,
                "Context maintenance purge runs by result.",
                ["result"],
                registry=registry,
            )
        except ValueError as exc:
            log.debug(f"context_metrics: install skipped: {exc}")
            return False
        _INSTALLS.append({
            "registry": registry,
            "publish_total": publish_total,
            "publish_duration": publish_duration,
            "scan_total": scan_total,
            "evaluate_total": evaluate_total,
            "queue_depth": queue_depth,
            "queue_oldest": queue_oldest,
            "purge_total": purge_total,
        })
        return True


def reset_for_tests() -> None:
    with _LOCK:
        _INSTALLS.clear()


def _snapshot() -> list[dict[str, Any]]:
    with _LOCK:
        return list(_INSTALLS)


def _norm(value: Any, allowed: tuple[str, ...], default: str) -> str:
    text = str(value or "").strip().lower()
    return text if text in allowed else default


def observe_publish(outcome: Any, duration: float | None = None) -> None:
    result = _norm(outcome, PUBLISH_OUTCOMES, "invalid")
    for inst in _snapshot():
        try:
            inst["publish_total"].labels(outcome=result).inc()
            if duration is not None:
                inst["publish_duration"].labels(outcome=result).observe(
                    max(0.0, float(duration)))
        except Exception as exc:
            log.debug(f"context_metrics: publish observe failed: {exc}")


def observe_due_scan(result: Any) -> None:
    value = _norm(result, SCAN_RESULTS, "error")
    for inst in _snapshot():
        try:
            inst["scan_total"].labels(result=value).inc()
        except Exception as exc:
            log.debug(f"context_metrics: scan observe failed: {exc}")


def observe_evaluate(outcome: Any) -> None:
    value = _norm(outcome, EVALUATE_OUTCOMES, "failed")
    for inst in _snapshot():
        try:
            inst["evaluate_total"].labels(outcome=value).inc()
        except Exception as exc:
            log.debug(f"context_metrics: evaluate observe failed: {exc}")


def observe_purge(result: Any) -> None:
    value = _norm(result, PURGE_RESULTS, "failed")
    for inst in _snapshot():
        try:
            inst["purge_total"].labels(result=value).inc()
        except Exception as exc:
            log.debug(f"context_metrics: purge observe failed: {exc}")


def set_queue_stats(stats: dict[str, dict[str, dict[str, Any]]] | None,
                    now: float | None = None) -> None:
    ts = time.time() if now is None else float(now)
    data = stats if isinstance(stats, dict) else {}
    installed = _snapshot()
    if not installed:
        return
    for inst in installed:
        for queue in QUEUES:
            states = data.get(queue) if isinstance(data.get(queue), dict) else {}
            for state, entry in states.items():
                item = entry if isinstance(entry, dict) else {}
                try:
                    count = max(0, int(item.get("count") or 0))
                    oldest = 0.0
                    if count:
                        oldest = max(0.0, ts - float(item.get("oldest_updated_at") or 0))
                    inst["queue_depth"].labels(queue=queue, state=str(state)).set(count)
                    inst["queue_oldest"].labels(queue=queue, state=str(state)).set(oldest)
                except Exception as exc:
                    log.debug(f"context_metrics: queue gauge set failed: {exc}")


def collect_context_metrics() -> dict[str, Any]:
    installed = _snapshot()
    if not installed:
        return {
            "grape_context_publish_total": None,
            "grape_context_publish_duration_seconds": None,
            "grape_context_due_scan_total": None,
            "grape_context_evaluate_total": None,
            "grape_context_queue_depth": None,
            "grape_context_queue_oldest_age_seconds": None,
            "grape_context_purge_total": None,
        }
    inst = installed[-1]
    return {
        "grape_context_publish_total": inst["publish_total"],
        "grape_context_publish_duration_seconds": inst["publish_duration"],
        "grape_context_due_scan_total": inst["scan_total"],
        "grape_context_evaluate_total": inst["evaluate_total"],
        "grape_context_queue_depth": inst["queue_depth"],
        "grape_context_queue_oldest_age_seconds": inst["queue_oldest"],
        "grape_context_purge_total": inst["purge_total"],
    }


__all__ = [
    "install",
    "observe_publish",
    "observe_due_scan",
    "observe_evaluate",
    "observe_purge",
    "set_queue_stats",
    "collect_context_metrics",
]