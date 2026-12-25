from __future__ import annotations

from typing import Any


_PROBE: Any = None
_FALLBACK: Any = None
_INJECT_FAIL: Any = None
_INSTALL_REGISTRY: Any = None

OUTCOME_REACHABLE = "reachable"
OUTCOME_UNREACHABLE = "unreachable"
OUTCOME_SKIPPED = "skipped"
OUTCOME_GUARD_OFF = "guard_off"
_OUTCOMES = frozenset({
    OUTCOME_REACHABLE, OUTCOME_UNREACHABLE, OUTCOME_SKIPPED, OUTCOME_GUARD_OFF,
})

REASON_DEGRADED = "degraded"
REASON_UNREACHABLE_FALLBACK = "unreachable_fallback"
REASON_NO_CANDIDATE = "no_candidate"
REASON_STRICT_BLOCKED = "strict_blocked"
REASON_EXCEPTION_FALLBACK = "exception_fallback"
_REASONS = frozenset({
    REASON_DEGRADED, REASON_UNREACHABLE_FALLBACK, REASON_NO_CANDIDATE,
    REASON_STRICT_BLOCKED, REASON_EXCEPTION_FALLBACK,
})

REASON_CANDIDATES_REJECTED = "candidates_rejected"
REASON_MISSING = "missing"
_INJECT_FAIL_REASONS = frozenset({
    REASON_NO_CANDIDATE, REASON_CANDIDATES_REJECTED, REASON_MISSING, REASON_DEGRADED,
})

KNOWN_SOURCES = frozenset({
    "explicit_config", "local_business_port", "server_base_url",
    "worker_connect_url", "exception_fallback", "unreachable_fallback",
})


def install(registry: Any) -> None:
    global _PROBE, _FALLBACK, _INJECT_FAIL, _INSTALL_REGISTRY
    from prometheus_client import Counter

    if _INSTALL_REGISTRY is registry and _PROBE is not None:
        return
    try:
        _new_probe = Counter(
            "grape_business_api_probe_total",
            "Business API candidate probe outcomes (Issue #6536).",
            ["outcome", "source"],
            registry=registry,
        )
        _new_fallback = Counter(
            "grape_business_api_guard_fallback_total",
            "Business API injection guard fallbacks (Issue #6536).",
            ["reason"],
            registry=registry,
        )
        _new_inject_fail = Counter(
            "grape_business_api_task_env_inject_fail_total",
            "Task env GRAPE_SERVER_URL injection failures (Issue #6810).",
            ["reason"],
            registry=registry,
        )
    except ValueError:
        return
    _PROBE = _new_probe
    _FALLBACK = _new_fallback
    _INJECT_FAIL = _new_inject_fail
    _INSTALL_REGISTRY = registry


def _bounded(value: str, allowed: frozenset, fallback: str) -> str:
    text = str(value or "").strip()
    return text if text in allowed else fallback


def observe_probe(outcome: str, source: str) -> None:
    if _PROBE is None:
        return
    try:
        _PROBE.labels(
            outcome=_bounded(outcome, _OUTCOMES, "unknown"),
            source=_bounded(source, KNOWN_SOURCES, "unknown"),
        ).inc()
    except (ValueError, KeyError, AttributeError):
        return


def observe_fallback(reason: str) -> None:
    if _FALLBACK is None:
        return
    try:
        _FALLBACK.labels(reason=_bounded(reason, _REASONS, "unknown")).inc()
    except (ValueError, KeyError, AttributeError):
        return


def observe_task_env_inject_fail(reason: str) -> None:
    if _INJECT_FAIL is None:
        return
    try:
        _INJECT_FAIL.labels(
            reason=_bounded(reason, _INJECT_FAIL_REASONS, "unknown")).inc()
    except (ValueError, KeyError, AttributeError):
        return
