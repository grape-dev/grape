from __future__ import annotations

import threading
from typing import Any

from src.kernel.config import log

DENIED_METRIC = "grape_session_scope_denied_total"
SHADOW_METRIC = "grape_session_scope_shadow_denied_total"
BYPASS_METRIC = "grape_session_scope_bypass_total"
RESOLVE_FAILED_METRIC = "grape_session_scope_resolve_failed_total"

CAPABILITIES = (
    "read",
    "issues:create",
    "issues:update",
    "issues:comment",
    "issues:comment:edit",
    "labels:write",
    "milestones:write",
    "pulls:write",
    "pulls:update",
    "pulls:comment",
    "pulls:unlink",
    "artifacts:clean",
    "git:push",
)

BYPASS_REASONS = ("chat_agent", "token_without_repo_key")

RESOLVE_FAILED_REASONS = ("resolve_error",)

REASONS = (
    "repo_not_in_session_scope",
    "capability_not_allowed_for_linked_repo",
    "linked_read_would_be_allowed",
)

_LOCK = threading.Lock()
_INSTALLS: list[dict] = []


def install(registry: Any) -> bool:
    with _LOCK:
        if any(item["registry"] is registry for item in _INSTALLS):
            return False
        try:
            from prometheus_client import Counter

            item = {
                "registry": registry,
                "denied": Counter(
                    DENIED_METRIC,
                    "Session-token git-repo calls rejected by the repository scope guard.",
                    ["capability", "reason"],
                    registry=registry,
                ),
                "resolve_failed": Counter(
                    RESOLVE_FAILED_METRIC,
                    "Session repository scope resolutions that failed and were not cached.",
                    ["reason"],
                    registry=registry,
                ),
                "bypass": Counter(
                    BYPASS_METRIC,
                    "Session tokens that bypass the repository scope guard by design.",
                    ["reason"],
                    registry=registry,
                ),
                "shadow": Counter(
                    SHADOW_METRIC,
                    "Session-token git-repo calls the scope guard would reject "
                    "(shadow mode only, behaviour unchanged).",
                    ["capability", "reason"],
                    registry=registry,
                ),
            }
        except ValueError:
            return False
        _INSTALLS.append(item)
        return True


def _bounded(value: str, allowed: tuple) -> str:
    text = str(value or "")
    return text if text in allowed else "other"


def _inc(kind: str, capability: str, reason: str) -> None:
    cap = _bounded(capability, CAPABILITIES)
    why = _bounded(reason, REASONS)
    with _LOCK:
        items = list(_INSTALLS)
    for item in items:
        try:
            item[kind].labels(capability=cap, reason=why).inc()
        except Exception as exc:
            log.debug("session_scope metrics inc failed: %s", exc)


def record_denied(capability: str, reason: str) -> None:
    _inc("denied", capability, reason)


def record_shadow_denied(capability: str, reason: str) -> None:
    _inc("shadow", capability, reason)


def record_resolve_failed(reason: str) -> None:
    why = str(reason or "")
    with _LOCK:
        items = list(_INSTALLS)
    for item in items:
        try:
            item["resolve_failed"].labels(
                reason=why if why in RESOLVE_FAILED_REASONS else "other").inc()
        except Exception as exc:
            log.debug("session_scope resolve_failed metric failed: %s", exc)


def record_bypass(reason: str) -> None:
    why = str(reason or "")
    with _LOCK:
        items = list(_INSTALLS)
    for item in items:
        try:
            item["bypass"].labels(reason=why if why in BYPASS_REASONS else "other").inc()
        except Exception as exc:
            log.debug("session_scope bypass metric failed: %s", exc)
