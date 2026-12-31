"""Outbound endpoint guard metrics for attachment, deploy evidence and plugin runner."""
from __future__ import annotations

import logging
import threading
from typing import Any

from src.kernel.endpoint_guard import (
    CODE_DNS,
    CODE_HOST,
    CODE_INVALID,
    CODE_PORT,
    CODE_PRIVATE,
    CODE_REDIRECT,
    CODE_REQUIRED,
    CODE_SCHEME,
    CODE_USERINFO,
)

log = logging.getLogger(__name__)

METRIC_EVENTS = "grape_outbound_guard_events_total"

_FEATURES = (
    "attachment_materialize",
    "deploy_evidence",
    "plugin_runner",
    "chat_analyze_image",
)
_OPERATIONS = ("download", "health_check", "call_http", "call_mcp_remote")
_OUTCOMES = ("allowed", "blocked", "degraded", "failed", "unknown")
_REASONS = (
    "ok",
    "redirect_blocked",
    "http_status",
    "invalid_json",
    "network_error",
    "timeout",
    "too_large",
    "host_not_allowed",
    "invalid_image",
    "unknown",
    CODE_REQUIRED,
    CODE_INVALID,
    CODE_SCHEME,
    CODE_HOST,
    CODE_USERINFO,
    CODE_PORT,
    CODE_PRIVATE,
    CODE_DNS,
    CODE_REDIRECT,
)

_LOCK = threading.Lock()
_INSTALLS: list[dict] = []


def _norm(value: Any, allowed: tuple[str, ...], default: str) -> str:
    text = str(value or "").strip()
    return text if text in allowed else default


def install(registry: Any) -> bool:
    with _LOCK:
        for inst in _INSTALLS:
            if inst["registry"] is registry:
                return False
        try:
            from prometheus_client import Counter
        except ImportError:
            return False
        try:
            events = Counter(
                METRIC_EVENTS,
                "Outbound endpoint guard outcomes by feature, operation, outcome and reason.",
                ("feature", "operation", "outcome", "reason"),
                registry=registry,
            )
        except ValueError:
            return False
        _INSTALLS.append({"registry": registry, "events": events})
        return True


def reset_for_tests() -> None:
    with _LOCK:
        _INSTALLS.clear()


def _snapshot() -> list[dict]:
    with _LOCK:
        return list(_INSTALLS)


def record(feature: Any, operation: Any, outcome: Any, reason: Any = "ok") -> None:
    feat = _norm(feature, _FEATURES, "unknown")
    op = _norm(operation, _OPERATIONS, "download")
    out = _norm(outcome, _OUTCOMES, "unknown")
    why = _norm(reason, _REASONS, "unknown")
    for inst in _snapshot():
        try:
            inst["events"].labels(
                feature=feat, operation=op, outcome=out, reason=why).inc()
        except Exception as e:
            log.debug(f"outbound_guard metric record skipped: {e}")
