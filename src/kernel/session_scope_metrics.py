"""Session-token repo scope metrics (denied / shadow-denied counters).

Background
----------
A worker session token used to be accepted for every hosted repository: the
git-repo passthrough only derived a provider credential and never compared the
repository with the token's own binding. The scope guard in
``src/api/session_repo_scope.py`` closes that hole and widens the allowed set to
the linked repositories of the running task's scene.

Logs alone are not enough to run this change safely: the rollout decision needs
a denominator (how many calls would be rejected per capability) and a way to
tell shadow mode from enforce mode on a dashboard. These counters provide both.

Layer constraints (same as ``cascade_converge_metrics``)
-------------------------------------------------------
- kernel must not import domains (``scripts/check-arch.py`` R1);
- the registry is owned by the insight domain, which calls ``install(registry)``
  at startup; until then every ``record_*`` call is a no-op, so worker packages
  without ``prometheus_client`` can still import this module;
- label values are clamped to fixed enumerations to keep cardinality bounded.
"""
from __future__ import annotations

import threading
from typing import Any

from src.kernel.config import log

DENIED_METRIC = "grape_session_scope_denied_total"
SHADOW_METRIC = "grape_session_scope_shadow_denied_total"
BYPASS_METRIC = "grape_session_scope_bypass_total"
RESOLVE_FAILED_METRIC = "grape_session_scope_resolve_failed_total"

#: Capability names declared by git-repo write endpoints (read is the default).
CAPABILITIES = (
    "read",
    "issues:create",
    "issues:update",
    "issues:comment",
    "issues:comment:edit",
    "labels:write",
    "milestones:write",
    "pulls:write",
    # 关联仓放行的字段受限 PR 更新（仅本任务 PR 的 title/body），与整体 pulls:write
    # 分开计数，否则放行面变化在指标上看不出来。
    "pulls:update",
    "pulls:comment",
    "pulls:unlink",
    "artifacts:clean",
    # git transport write channel (proxy receive-pack): denied on linked repositories,
    # so it must be visible on its own instead of collapsing into "other".
    "git:push",
)

#: Session tokens that stay outside the guard on purpose. Both channels are kept on
#: the old behaviour: a chat token acts as the human behind it, and a legacy token
#: without a repo binding cannot be attributed at all. Counting them makes the
#: remaining exposure measurable before the switch is turned to enforce.
BYPASS_REASONS = ("chat_agent", "token_without_repo_key")

#: Reasons a scope resolution collapsed to "session repository only". Kept separate from
#: the denial counter: a failure is not a policy decision, and a silent collapse would
#: otherwise be indistinguishable from a scene that genuinely has no linked repositories.
RESOLVE_FAILED_REASONS = ("resolve_error",)

#: Rejection reasons: repo outside the allowed set, or a capability that the
#: linked repositories do not grant. ``linked_read_would_be_allowed`` only ever
#: appears in shadow mode (read-side relaxation that enforce mode applies).
REASONS = (
    "repo_not_in_session_scope",
    "capability_not_allowed_for_linked_repo",
    "linked_read_would_be_allowed",
)

_LOCK = threading.Lock()
_INSTALLS: list[dict] = []


def install(registry: Any) -> bool:
    """Register the scope counters on a CollectorRegistry (idempotent per registry)."""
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
        except ValueError:  # pragma: no cover - duplicate registration on the same registry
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
        except Exception as exc:  # noqa: BLE001 - metrics must never break the request
            log.debug("session_scope metrics inc failed: %s", exc)


def record_denied(capability: str, reason: str) -> None:
    """Count an enforced rejection (403 returned to the caller)."""
    _inc("denied", capability, reason)


def record_shadow_denied(capability: str, reason: str) -> None:
    """Count a rejection that shadow mode logged but did not enforce."""
    _inc("shadow", capability, reason)


def record_resolve_failed(reason: str) -> None:
    """Count a failed scope resolution (never a policy decision)."""
    why = str(reason or "")
    with _LOCK:
        items = list(_INSTALLS)
    for item in items:
        try:
            item["resolve_failed"].labels(
                reason=why if why in RESOLVE_FAILED_REASONS else "other").inc()
        except Exception as exc:  # noqa: BLE001 - metrics must never break the request
            log.debug("session_scope resolve_failed metric failed: %s", exc)


def record_bypass(reason: str) -> None:
    """Count a session token that the guard deliberately does not scope."""
    why = str(reason or "")
    with _LOCK:
        items = list(_INSTALLS)
    for item in items:
        try:
            item["bypass"].labels(reason=why if why in BYPASS_REASONS else "other").inc()
        except Exception as exc:  # noqa: BLE001 - metrics must never break the request
            log.debug("session_scope bypass metric failed: %s", exc)