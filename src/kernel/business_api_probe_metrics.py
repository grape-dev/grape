from __future__ import annotations

from typing import Any


_PROBE: Any = None
_FALLBACK: Any = None
_INJECT_FAIL: Any = None
_STAGE_PROBE: Any = None
_STAGE_BUDGET: Any = None
_INSTALL_REGISTRY: Any = None

OUTCOME_REACHABLE = "reachable"
OUTCOME_UNREACHABLE = "unreachable"
OUTCOME_SKIPPED = "skipped"
OUTCOME_GUARD_OFF = "guard_off"
_OUTCOMES = frozenset({
    OUTCOME_REACHABLE, OUTCOME_UNREACHABLE, OUTCOME_SKIPPED, OUTCOME_GUARD_OFF,
})

REASON_DEGRADED = "degraded"
REASON_DENIED_DEGRADED = "denied_degraded"
REASON_UNREACHABLE_FALLBACK = "unreachable_fallback"
REASON_NO_CANDIDATE = "no_candidate"
REASON_STRICT_BLOCKED = "strict_blocked"
REASON_EXCEPTION_FALLBACK = "exception_fallback"
_REASONS = frozenset({
    REASON_DEGRADED, REASON_DENIED_DEGRADED, REASON_UNREACHABLE_FALLBACK,
    REASON_NO_CANDIDATE, REASON_STRICT_BLOCKED, REASON_EXCEPTION_FALLBACK,
})

# 阶段枚举（Issue #7602）：阶段数固定，标签基数由阶段 × outcome × attribution 决定。
STAGE_HEALTH = "health"
STAGE_ISSUES = "issues"
_STAGES = frozenset({STAGE_HEALTH, STAGE_ISSUES})

STAGE_OUTCOME_REACHABLE = "reachable"
STAGE_OUTCOME_UNREACHABLE = "unreachable"
STAGE_OUTCOME_BUDGET_EXHAUSTED = "budget_exhausted"
_STAGE_OUTCOMES = frozenset({
    STAGE_OUTCOME_REACHABLE, STAGE_OUTCOME_UNREACHABLE,
    STAGE_OUTCOME_BUDGET_EXHAUSTED,
})

# 探测判定字面量：`prompt_builder` 的阶段明细与指标标签取自同一枚举，两处不再各写一份。
ATTRIBUTION_DENIED = "denied"
ATTRIBUTION_FRONTEND_TAKEOVER = "frontend_takeover"
ATTRIBUTION_PROBE_BUDGET = "probe_budget"
ERROR_BUDGET_EXHAUSTED = "budget_exhausted"

STAGE_ATTRIBUTION_NONE = "none"
STAGE_ATTRIBUTION_DENIED = ATTRIBUTION_DENIED
STAGE_ATTRIBUTION_FRONTEND_TAKEOVER = ATTRIBUTION_FRONTEND_TAKEOVER
STAGE_ATTRIBUTION_TIMEOUT = "timeout"
STAGE_ATTRIBUTION_CONNECT_ERROR = "connect_error"
STAGE_ATTRIBUTION_HTTP_ERROR = "http_error"
STAGE_ATTRIBUTION_BUDGET_EXHAUSTED = ERROR_BUDGET_EXHAUSTED
STAGE_ATTRIBUTION_EXCEPTION = "exception"
STAGE_ATTRIBUTION_OTHER = "other"
_STAGE_ATTRIBUTIONS = frozenset({
    STAGE_ATTRIBUTION_NONE, STAGE_ATTRIBUTION_DENIED,
    STAGE_ATTRIBUTION_FRONTEND_TAKEOVER, STAGE_ATTRIBUTION_TIMEOUT,
    STAGE_ATTRIBUTION_CONNECT_ERROR, STAGE_ATTRIBUTION_HTTP_ERROR,
    STAGE_ATTRIBUTION_BUDGET_EXHAUSTED, STAGE_ATTRIBUTION_EXCEPTION,
    STAGE_ATTRIBUTION_OTHER,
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
    _STAGE_PROBE = _new_stage_probe
    _STAGE_BUDGET = _new_stage_budget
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


def observe_probe_stage(stage: str, outcome: str, attribution: str) -> None:
    """记一次单阶段探测结果与归因（Issue #7602）。

    `stage` / `outcome` / `attribution` 全取固定枚举：阶段数固定，归因由
    `error_type` 与探测判定折叠而来，越界值落 `other`/`unknown`，基数有界。
    """
    if _STAGE_PROBE is None:
        return
    try:
        _STAGE_PROBE.labels(
            stage=_bounded(stage, _STAGES, "unknown"),
            outcome=_bounded(outcome, _STAGE_OUTCOMES, "unknown"),
            attribution=_bounded(attribution, _STAGE_ATTRIBUTIONS, "other"),
        ).inc()
    except (ValueError, KeyError, AttributeError):
        return


def observe_stage_budget_exhausted(stage: str) -> None:
    """记一次「预算被前一阶段吃满、本阶段未发起」的耗尽（Issue #7602）。"""
    if _STAGE_BUDGET is None:
        return
    try:
        _STAGE_BUDGET.labels(stage=_bounded(stage, _STAGES, "unknown")).inc()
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
