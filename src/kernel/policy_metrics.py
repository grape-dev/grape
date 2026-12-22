"""Prompt-policy counters for untrusted-content gating and tool denial.

The policy gates produce deny/shadow/error decisions on the task path.  Without
counters, tuning the shadow rules and proving the gates are live depends on
grepping audit files or process logs.  Collectors are defined in kernel (kernel
must not import domains) and registered by the insight observability registry
through ``install(registry)``; until installed every ``record_*`` call is a
no-op so worker packages without ``prometheus_client`` still import this file.
``heartbeat_snapshot()`` carries the worker-side cumulative counts to the
heartbeat columns so insight can export them as node-level series.

Labels are fixed enumerations to keep Prometheus cardinality bounded.
"""
from __future__ import annotations

import logging
import threading
from typing import Any

log = logging.getLogger("devops-bot")

# Canonical worker node-metric keys (heartbeat payload / DB / insight export).
# Keep every literal here only; runtime, migration and insight derive from these.
METRIC_UNTRUSTED_BLOCKED = "policy_untrusted_blocked_total"
METRIC_DENY_PROMPT_INJECTION = "policy_deny_prompt_injection_total"
METRIC_SHADOW_MATCH = "policy_shadow_match_total"
METRIC_TOOL_DENIED = "policy_tool_denied_total"
METRIC_ERROR_PROMPT_INJECTION = "policy_error_prompt_injection_total"
METRIC_ERROR_COMMAND_GUARD = "policy_error_command_guard_total"

# untrusted_blocked counts real untrusted-content blocks only; policy
# availability failures (ImportError/exception) are counted under error labels
# so tuning does not confuse detector availability with content blocks.
UNTRUSTED_BLOCKED_METRIC = "grape_policy_untrusted_blocked_total"
POLICY_DENY_METRIC = "grape_policy_deny_total"
SHADOW_MATCH_METRIC = "grape_policy_shadow_match_total"
TOOL_DENIED_METRIC = "grape_policy_tool_denied_total"
POLICY_ERROR_METRIC = "grape_policy_error_total"

CHECKS = ("prompt_injection", "command_guard")

#: 单一指标清单：metric_key -> 进程内累计计数键。
#: node_metrics_table / runtime 心跳 / insight 导出都必须从这里派生，禁止再写字面量。
POLICY_METRIC_COUNT_KEYS = {
    METRIC_UNTRUSTED_BLOCKED: "untrusted_blocked",
    METRIC_DENY_PROMPT_INJECTION: "deny:prompt_injection",
    METRIC_SHADOW_MATCH: "shadow",
    METRIC_TOOL_DENIED: "tool_denied",
    METRIC_ERROR_PROMPT_INJECTION: "error:prompt_injection",
    METRIC_ERROR_COMMAND_GUARD: "error:command_guard",
}
POLICY_METRIC_KEYS = tuple(POLICY_METRIC_COUNT_KEYS)

_LOCK = threading.Lock()
_INSTALLS: list[dict] = []
_COUNTS: dict[str, int] = {}
_METRIC_INC_DEGRADED_WARNED = False


def install(registry: Any) -> bool:
    """Register the policy counters on a CollectorRegistry (idempotent)."""
    with _LOCK:
        if any(item["registry"] is registry for item in _INSTALLS):
            return False
        try:
            from prometheus_client import Counter
        except ImportError:  # pragma: no cover - worker packages may omit it
            return False
        try:
            item = {
                "registry": registry,
                "untrusted_blocked": Counter(
                    UNTRUSTED_BLOCKED_METRIC,
                    "Untrusted prompt content blocked before an agent backend ran.",
                    registry=registry,
                ),
                "deny": Counter(
                    POLICY_DENY_METRIC,
                    "Input policy denials by check.",
                    ("check",),
                    registry=registry,
                ),
                "shadow": Counter(
                    SHADOW_MATCH_METRIC,
                    "Semantic prompt-injection shadow matches (allowed, audit only).",
                    registry=registry,
                ),
                "tool_denied": Counter(
                    TOOL_DENIED_METRIC,
                    "Command/tool invocations denied by the command guard.",
                    registry=registry,
                ),
                "error": Counter(
                    POLICY_ERROR_METRIC,
                    "Policy detector/guard failures (fail-closed).",
                    ("check",),
                    registry=registry,
                ),
            }
        except ValueError:  # pragma: no cover - duplicate registration
            return False
        _INSTALLS.append(item)
        return True


def reset_for_tests() -> None:
    global _METRIC_INC_DEGRADED_WARNED
    with _LOCK:
        _INSTALLS.clear()
        _COUNTS.clear()
        _METRIC_INC_DEGRADED_WARNED = False


def _bounded_check(check: Any) -> str:
    text = str(check or "")
    return text if text in CHECKS else "other"


def _inc(kind: str, check: str | None = None) -> None:
    with _LOCK:
        key = kind if check is None else f"{kind}:{_bounded_check(check)}"
        _COUNTS[key] = _COUNTS.get(key, 0) + 1
        items = list(_INSTALLS)
    for item in items:
        try:
            counter = item[kind]
            if check is None:
                counter.inc()
            else:
                counter.labels(check=_bounded_check(check)).inc()
        except Exception as exc:  # noqa: BLE001 - metrics must never break tasks
            global _METRIC_INC_DEGRADED_WARNED
            with _LOCK:
                first = not _METRIC_INC_DEGRADED_WARNED
                _METRIC_INC_DEGRADED_WARNED = True
            if first:
                log.warning("policy metric inc degraded: %s", type(exc).__name__)


def record_untrusted_blocked() -> None:
    _inc("untrusted_blocked")


def record_policy_deny(check: str = "prompt_injection") -> None:
    _inc("deny", check)


def record_shadow_match() -> None:
    _inc("shadow")


def record_tool_denied() -> None:
    _inc("tool_denied")


def record_policy_error(check: str = "other") -> None:
    _inc("error", check)


def snapshot() -> dict[str, int]:
    """Process-local cumulative counts, independent of a Prometheus registry."""
    with _LOCK:
        return dict(_COUNTS)


def heartbeat_snapshot() -> dict[str, int]:
    """Cumulative counts keyed by runtime_credentials columns for heartbeat.

    Worker processes have no /metrics endpoint and may not ship prometheus_client;
    the heartbeat columns let insight export node-level series for the gates that
    actually execute inside workers.
    """
    with _LOCK:
        return {
            metric_key: int(_COUNTS.get(count_key, 0))
            for metric_key, count_key in POLICY_METRIC_COUNT_KEYS.items()
        }
