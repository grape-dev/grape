from __future__ import annotations

import logging
import threading
from typing import Any

log = logging.getLogger("devops-bot")

METRIC_UNTRUSTED_BLOCKED = "policy_untrusted_blocked_total"
METRIC_DENY_PROMPT_INJECTION = "policy_deny_prompt_injection_total"
METRIC_SHADOW_MATCH = "policy_shadow_match_total"
METRIC_TOOL_DENIED = "policy_tool_denied_total"
METRIC_ERROR_PROMPT_INJECTION = "policy_error_prompt_injection_total"
METRIC_ERROR_COMMAND_GUARD = "policy_error_command_guard_total"

UNTRUSTED_BLOCKED_METRIC = "grape_policy_untrusted_blocked_total"
POLICY_DENY_METRIC = "grape_policy_deny_total"
SHADOW_MATCH_METRIC = "grape_policy_shadow_match_total"
TOOL_DENIED_METRIC = "grape_policy_tool_denied_total"
POLICY_ERROR_METRIC = "grape_policy_error_total"

CHECKS = ("prompt_injection", "command_guard")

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
    with _LOCK:
        if any(item["registry"] is registry for item in _INSTALLS):
            return False
        try:
            from prometheus_client import Counter
        except ImportError:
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
        except ValueError:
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
        except Exception as exc:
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
    with _LOCK:
        return dict(_COUNTS)


def heartbeat_snapshot() -> dict[str, int]:
    with _LOCK:
        return {
            metric_key: int(_COUNTS.get(count_key, 0))
            for metric_key, count_key in POLICY_METRIC_COUNT_KEYS.items()
        }
