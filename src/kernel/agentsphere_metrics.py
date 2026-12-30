from __future__ import annotations

from typing import Any

from src.kernel.config import log

_INSTALL_REGISTRY: Any = None
_OPERATIONS: Any = None
_DURATION: Any = None

KNOWN_OPERATIONS = (
    "health", "list_templates", "list_sandboxes", "sandbox_metadata",
    "create", "connect", "kill", "refresh", "run_cmd", "run_command",
    "run_long_cmd", "write_file", "read_file", "read_file_bytes",
    "file_exists", "list_files", "pty_create",
)
KNOWN_REASONS = (
    "ok", "quota", "transport", "auth", "timeout", "not_found",
    "config", "invalid_input", "other", "unknown",
)
_DURATION_BUCKETS = (0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120, 300,
                     600, 1800)


def normalize_reason(value: Any) -> str:
    cls = getattr(value, "code", "")
    if not cls and isinstance(value, BaseException):
        name = type(value).__name__.lower()
        msg = str(value).lower()
    else:
        name = ""
        msg = str(value or "").strip().lower()
    token = str(cls or name or msg).strip().lower()
    if token in KNOWN_REASONS:
        return token
    if "quota" in token or "rate" in token or "429" in token or "limit" in msg:
        return "quota"
    if "transport" in token or "connection" in token or "network" in token:
        return "transport"
    if "auth" in token or "401" in msg or "403" in msg:
        return "auth"
    if "timeout" in token or "timed out" in msg:
        return "timeout"
    if "not_found" in token or "not found" in msg or "404" in msg:
        return "not_found"
    if "config" in token or "missing" in token or "invalid" in token:
        return "config"
    if not token:
        return "unknown"
    return "other"


def install(registry: Any) -> None:
    global _INSTALL_REGISTRY, _OPERATIONS, _DURATION
    from prometheus_client import Counter, Histogram

    if _INSTALL_REGISTRY is registry and _OPERATIONS is not None:
        return
    try:
        operations = Counter(
            "grape_agentsphere_operations_total",
            "AgentSphere sandbox SDK operation outcomes by operation and reason (A13).",
            ["operation", "outcome", "reason"], registry=registry)
        duration = Histogram(
            "grape_agentsphere_operation_duration_seconds",
            "AgentSphere sandbox SDK operation latency by operation and outcome (A13).",
            ["operation", "outcome"], buckets=_DURATION_BUCKETS,
            registry=registry)
    except Exception as exc:  # noqa: BLE001
        log.debug(f"agentsphere_metrics install skipped: {exc}")
        return
    _OPERATIONS, _DURATION, _INSTALL_REGISTRY = operations, duration, registry


def record_operation(operation: str, outcome: str, duration_ms: float,
                     reason: str = "ok") -> None:
    if _OPERATIONS is None:
        return
    op = str(operation or "unknown")[:32]
    res = "ok" if outcome == "ok" else "error"
    reason_token = normalize_reason(reason)
    try:
        _OPERATIONS.labels(operation=op, outcome=res,
                           reason=reason_token).inc()
        if _DURATION is not None:
            _DURATION.labels(operation=op, outcome=res).observe(
                max(0.0, float(duration_ms) / 1000.0))
    except Exception as exc:  # noqa: BLE001
        log.debug(f"agentsphere_metrics record failed: {exc}")


def reset_for_tests() -> None:
    global _INSTALL_REGISTRY, _OPERATIONS, _DURATION
    _INSTALL_REGISTRY = None
    _OPERATIONS = None
    _DURATION = None
