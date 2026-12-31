"""Prometheus metrics for worker package OBS distribution.

Issue #8661 A13: expose download 302/proxy/503 and code_ahead signals to
Prometheus in addition to logs and the in-process snapshot.
"""
from __future__ import annotations

import logging
import threading
from typing import Any

log = logging.getLogger("devops-bot")

DOWNLOAD_TOTAL_METRIC = "grape_worker_package_download_total"
DOWNLOAD_503_TOTAL_METRIC = "grape_worker_package_download_503_total"
PROXY_DOWNLOAD_TOTAL_METRIC = "grape_worker_package_proxy_download_total"
CODE_AHEAD_TOTAL_METRIC = "grape_worker_package_code_ahead_alerts_total"

_DOWNLOAD_STATUSES = frozenset({"302", "200", "503"})
_DOWNLOAD_REASONS = frozenset({
    "manifest_missing", "object_missing", "obs_unavailable", "unknown",
})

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
                "download": Counter(
                    DOWNLOAD_TOTAL_METRIC,
                    "Worker package OBS download responses by HTTP status.",
                    ["status"],
                    registry=registry,
                ),
                "download_503": Counter(
                    DOWNLOAD_503_TOTAL_METRIC,
                    "Worker package OBS download 503 responses by reason.",
                    ["reason"],
                    registry=registry,
                ),
                "proxy": Counter(
                    PROXY_DOWNLOAD_TOTAL_METRIC,
                    "Worker package OBS downloads served through the proxy fallback.",
                    registry=registry,
                ),
                "code_ahead": Counter(
                    CODE_AHEAD_TOTAL_METRIC,
                    "Worker package code_ahead alerts (code advanced, package not published).",
                    registry=registry,
                ),
            }
        except ValueError:
            return False
        _INSTALLS.append(_inst)
        return True


def _status_label(status) -> str:
    try:
        code = int(status)
    except (TypeError, ValueError):
        return "other"
    text = str(code)
    return text if text in _DOWNLOAD_STATUSES else "other"


def _reason_label(reason: str) -> str:
    raw = str(reason or "").strip().lower()
    return raw if raw in _DOWNLOAD_REASONS else "unknown"


def record_download(status=0, reason: str = "") -> None:
    status_label = _status_label(status)
    reason_label = _reason_label(reason)
    with _LOCK:
        for inst in _INSTALLS:
            try:
                inst["download"].labels(status=status_label).inc()
                if status_label == "503":
                    inst["download_503"].labels(reason=reason_label).inc()
            except Exception as _e:
                log.debug(f"worker_package_metrics.record_download skipped: {_e}")


def record_proxy_download() -> None:
    with _LOCK:
        for inst in _INSTALLS:
            try:
                inst["proxy"].inc()
            except Exception as _e:
                log.debug(f"worker_package_metrics.record_proxy_download skipped: {_e}")


def record_code_ahead() -> None:
    with _LOCK:
        for inst in _INSTALLS:
            try:
                inst["code_ahead"].inc()
            except Exception as _e:
                log.debug(f"worker_package_metrics.record_code_ahead skipped: {_e}")