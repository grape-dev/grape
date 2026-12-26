from __future__ import annotations

from typing import Any


_UNCLAIMED: Any = None
_INSTALL_REGISTRY: Any = None


def install(registry: Any) -> None:
    global _UNCLAIMED, _INSTALL_REGISTRY
    from prometheus_client import Counter

    if _INSTALL_REGISTRY is registry and _UNCLAIMED is not None:
        return
    try:
        _new = Counter(
            "grape_chat_queue_unclaimed_total",
            "Chat queue tasks unclaimed past HEALTH_STALE_QUEUED_THRESHOLD, "
            "by outcome (stale_wait=engine claimable / stale_failed=converged) "
            "(Issue #4742).",
            ["outcome"],
            registry=registry,
        )
    except ValueError:
        return
    _UNCLAIMED = _new
    _INSTALL_REGISTRY = registry


def record_unclaimed(outcome: str) -> None:
    if _UNCLAIMED is None:
        return
    try:
        _UNCLAIMED.labels(outcome=str(outcome or "unknown")).inc()
    except Exception:
        pass


STALE_SCAN_INTERVAL_S = 60

_ENQUEUE_TPS_BUDGET = 50
_SEEN_ROUNDS = 8
_SEEN_PER_ROUND = _ENQUEUE_TPS_BUDGET * STALE_SCAN_INTERVAL_S
_SEEN_MAX = _SEEN_ROUNDS * _SEEN_PER_ROUND
_seen: dict = {}


def record_unclaimed_once(outcome: str, task_id: str) -> None:
    key = (str(outcome or "unknown"), str(task_id or ""))
    if key in _seen:
        return
    if len(_seen) >= _SEEN_MAX:
        try:
            _seen.pop(next(iter(_seen)))
        except Exception:
            pass
    _seen[key] = None
    record_unclaimed(outcome)
