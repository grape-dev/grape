from __future__ import annotations

import threading
from typing import Any

from src.kernel.config import log

FAILED_TOTAL_METRIC = "grape_sandbox_status_report_failed_total"
SETUP_FAILED_TOTAL_METRIC = "grape_sandbox_setup_failed_total"
SETUP_RETRY_EXHAUSTED_TOTAL_METRIC = "grape_sandbox_setup_retry_exhausted_total"
SETUP_QUEUED_LONG_TOTAL_METRIC = "grape_sandbox_setup_queued_long_total"
QUEUE_WAKEUP_TOTAL_METRIC = "grape_sandbox_queue_wakeup_total"
CAPACITY_INCONSISTENT_TOTAL_METRIC = "grape_sandbox_capacity_inconsistent_total"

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
                "failed": Counter(
                    FAILED_TOTAL_METRIC,
                    "Sandbox status report failures by HTTP status (0 = network/retries exhausted).",
                    ["status"],
                    registry=registry,
                ),
                "setup_failed": Counter(
                    SETUP_FAILED_TOTAL_METRIC,
                    "Cloud sandbox setup failures by reason and provider.",
                    ["reason", "provider"],
                    registry=registry,
                ),
                "setup_exhausted": Counter(
                    SETUP_RETRY_EXHAUSTED_TOTAL_METRIC,
                    "Cloud sandbox setup failures where the capacity retry budget was exhausted.",
                    ["reason", "provider"],
                    registry=registry,
                ),
                "queued_long": Counter(
                    SETUP_QUEUED_LONG_TOTAL_METRIC,
                    "Tasks queued past the long-queue threshold waiting for sandbox capacity "
                    "(alert only; task stays queued).",
                    ["provider"],
                    registry=registry,
                ),
                "queue_wakeup": Counter(
                    QUEUE_WAKEUP_TOTAL_METRIC,
                    "Earliest-queued task woken when a sandbox slot was released.",
                    ["provider"],
                    registry=registry,
                ),
                "capacity_inconsistent": Counter(
                    CAPACITY_INCONSISTENT_TOTAL_METRIC,
                    "Provider declared max_sandboxes exceeds real pool capacity "
                    "(declared room but no_more_resource).",
                    ["provider"],
                    registry=registry,
                ),
            }
        except ValueError:
            return False
        _INSTALLS.append(_inst)
        return True


def _norm_status(status) -> str:
    try:
        code = int(status)
    except (TypeError, ValueError):
        return "0"
    return str(code if code >= 0 else 0)


def record_failure(status=0) -> None:
    label = _norm_status(status)
    with _LOCK:
        for inst in _INSTALLS:
            try:
                inst["failed"].labels(status=label).inc()
            except Exception as _e:
                log.debug(f"sandbox_status_metrics.record_failure skipped: {_e}")


def record_setup_failure(reason: Any = "", provider: Any = "", exhausted: bool = False) -> None:
    _reason = str(reason or "other")
    _provider = str(provider or "")
    with _LOCK:
        for inst in _INSTALLS:
            try:
                inst["setup_failed"].labels(reason=_reason, provider=_provider).inc()
                if exhausted:
                    inst["setup_exhausted"].labels(reason=_reason, provider=_provider).inc()
            except Exception as _e:
                log.debug(f"sandbox_status_metrics.record_setup_failure skipped: {_e}")

def record_queued_long(provider: Any = "") -> None:
    _provider = str(provider or "")
    with _LOCK:
        for inst in _INSTALLS:
            try:
                inst["queued_long"].labels(provider=_provider).inc()
            except Exception as _e:
                log.debug(f"sandbox_status_metrics.record_queued_long skipped: {_e}")


def record_queue_wakeup(provider: Any = "") -> None:
    _provider = str(provider or "")
    with _LOCK:
        for inst in _INSTALLS:
            try:
                inst["queue_wakeup"].labels(provider=_provider).inc()
            except Exception as _e:
                log.debug(f"sandbox_status_metrics.record_queue_wakeup skipped: {_e}")


def record_capacity_inconsistent(provider: Any = "") -> None:
    _provider = str(provider or "")
    with _LOCK:
        for inst in _INSTALLS:
            try:
                inst["capacity_inconsistent"].labels(provider=_provider).inc()
            except Exception as _e:
                log.debug(f"sandbox_status_metrics.record_capacity_inconsistent skipped: {_e}")
