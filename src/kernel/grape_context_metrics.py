"""Installable Prometheus collectors for the grape-context engine.

Kernel holds the collectors because kernel cannot import domains; the insight
observability registry calls ``install(registry)`` at startup. Before installation
every observe call is a no-op. Queue gauges are pushed by the management process
scheduler from its mgmt-owned queue store; scan, evaluate and publish series are
event-driven counters and histograms.
"""
from __future__ import annotations

import logging
import threading
from typing import Any

_log = logging.getLogger("devops-bot")
_LOCK = threading.Lock()
_INSTALLS: list[dict[str, Any]] = []

QUEUE_DEPTH_METRIC = "grape_context_queue_depth"
QUEUE_OLDEST_AGE_METRIC = "grape_context_queue_oldest_age_seconds"
SCAN_TOTAL_METRIC = "grape_context_due_scan_total"
SCAN_DURATION_METRIC = "grape_context_due_scan_duration_seconds"
EVALUATE_TOTAL_METRIC = "grape_context_evaluate_total"
PUBLISH_TOTAL_METRIC = "grape_context_publish_total"
PUBLISH_RETRIES_METRIC = "grape_context_publish_retries_scheduled_total"
PUBLISH_DURATION_METRIC = "grape_context_publish_duration_seconds"
WEBHOOK_PURGE_METRIC = "grape_context_webhook_purge_total"

QUEUE_STATES = ("pending", "failed", "ready")
SCAN_RESULTS = ("ok", "time_limited", "error")
EVALUATE_OUTCOMES = ("failed", "dropped", "skipped", "ready", "changed")
PUBLISH_OUTCOMES = ("success", "failure", "conflict", "lock_busy")
PURGE_RESULTS = ("ok", "failed")

# Same duration buckets as org_metrics/metrics histograms so cross-feature
# dashboards compare quantiles on the same edges; 600s covers the configured
# scan budget plus one extraction timeout.
_BUCKETS = (0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 300, 600)


def install(registry: Any) -> bool:
    with _LOCK:
        if any(inst["registry"] is registry for inst in _INSTALLS):
            return False
        try:
            from prometheus_client import Counter, Gauge, Histogram

            inst = {
                "registry": registry,
                "queue_depth": Gauge(
                    QUEUE_DEPTH_METRIC,
                    "grape-context scheduling queue rows by state.",
                    ["state"],
                    registry=registry,
                ),
                "queue_oldest": Gauge(
                    QUEUE_OLDEST_AGE_METRIC,
                    "Age in seconds of the oldest grape-context queue row by state.",
                    ["state"],
                    registry=registry,
                ),
                "scan_total": Counter(
                    SCAN_TOTAL_METRIC,
                    "grape-context due scan rounds by result.",
                    ["result"],
                    registry=registry,
                ),
                "scan_duration": Histogram(
                    SCAN_DURATION_METRIC,
                    "grape-context due scan wall-clock duration in seconds.",
                    registry=registry,
                    buckets=_BUCKETS,
                ),
                "evaluate_total": Counter(
                    EVALUATE_TOTAL_METRIC,
                    "grape-context unit evaluations by outcome.",
                    ["outcome"],
                    registry=registry,
                ),
                "publish_total": Counter(
                    PUBLISH_TOTAL_METRIC,
                    "grape-context publish attempts by outcome.",
                    ["outcome"],
                    registry=registry,
                ),
                "publish_retries": Counter(
                    PUBLISH_RETRIES_METRIC,
                    "grape-context publish retries scheduled after failure or conflict.",
                    registry=registry,
                ),
                "publish_duration": Histogram(
                    PUBLISH_DURATION_METRIC,
                    "grape-context publish attempt duration in seconds.",
                    ["outcome"],
                    registry=registry,
                    buckets=_BUCKETS,
                ),
                "webhook_purge": Counter(
                    WEBHOOK_PURGE_METRIC,
                    "grape-context consumed webhook inbox purge runs by result.",
                    ["result"],
                    registry=registry,
                ),
            }
        except Exception as exc:  # noqa: BLE001 - prometheus missing or duplicate registration
            _log.debug(f"grape_context_metrics: install skipped: {exc}")
            return False
        _INSTALLS.append(inst)
        return True


def _norm(value: Any, allowed: tuple[str, ...], fallback: str) -> str:
    text = str(value or "").strip().lower()
    return text if text in allowed else fallback


def set_queue_stats(stats: dict[str, Any] | None, now: float) -> None:
    """Push queue depth and oldest-row age for every known state.

    ``stats`` maps state to ``{"count": int, "oldest_updated_at": float}``; missing
    states are written as zero so stale gauge values clear after a queue drains.
    """
    data = stats if isinstance(stats, dict) else {}
    with _LOCK:
        installs = list(_INSTALLS)
    for inst in installs:
        for state in QUEUE_STATES:
            entry = data.get(state) if isinstance(data.get(state), dict) else {}
            try:
                count = max(0, int(entry.get("count") or 0))
            except (TypeError, ValueError):
                count = 0
            oldest = 0.0
            if count:
                try:
                    oldest = max(0.0, float(now) - float(entry.get("oldest_updated_at") or 0))
                except (TypeError, ValueError):
                    oldest = 0.0
            try:
                inst["queue_depth"].labels(state=state).set(count)
                inst["queue_oldest"].labels(state=state).set(oldest)
            except Exception as exc:  # noqa: BLE001 - metrics never block processing
                _log.debug(f"grape_context_metrics: queue gauge update failed: {exc}")


def observe_due_scan(result: str, duration: float | None = None) -> None:
    outcome = _norm(result, SCAN_RESULTS, "error")
    with _LOCK:
        installs = list(_INSTALLS)
    for inst in installs:
        try:
            inst["scan_total"].labels(result=outcome).inc()
            if duration is not None:
                inst["scan_duration"].observe(max(0.0, float(duration)))
        except Exception as exc:  # noqa: BLE001
            _log.debug(f"grape_context_metrics: scan observe failed: {exc}")


def observe_evaluate(outcome: str) -> None:
    result = _norm(outcome, EVALUATE_OUTCOMES, "failed")
    with _LOCK:
        installs = list(_INSTALLS)
    for inst in installs:
        try:
            inst["evaluate_total"].labels(outcome=result).inc()
        except Exception as exc:  # noqa: BLE001
            _log.debug(f"grape_context_metrics: evaluate observe failed: {exc}")


def observe_publish(outcome: str, duration: float | None = None) -> None:
    result = _norm(outcome, PUBLISH_OUTCOMES, "failure")
    with _LOCK:
        installs = list(_INSTALLS)
    for inst in installs:
        try:
            inst["publish_total"].labels(outcome=result).inc()
            if duration is not None:
                inst["publish_duration"].labels(outcome=result).observe(
                    max(0.0, float(duration)))
        except Exception as exc:  # noqa: BLE001
            _log.debug(f"grape_context_metrics: publish observe failed: {exc}")


def record_publish_retry() -> None:
    with _LOCK:
        installs = list(_INSTALLS)
    for inst in installs:
        try:
            inst["publish_retries"].inc()
        except Exception as exc:  # noqa: BLE001
            _log.debug(f"grape_context_metrics: publish retry observe failed: {exc}")


def observe_webhook_purge(result: str) -> None:
    outcome = _norm(result, PURGE_RESULTS, "failed")
    with _LOCK:
        installs = list(_INSTALLS)
    for inst in installs:
        try:
            inst["webhook_purge"].labels(result=outcome).inc()
        except Exception as exc:  # noqa: BLE001
            _log.debug(f"grape_context_metrics: purge observe failed: {exc}")
