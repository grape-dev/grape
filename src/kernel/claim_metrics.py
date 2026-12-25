from __future__ import annotations

from typing import Any


_REJECTED: Any = None
_DEGRADED: Any = None
_INSTALL_REGISTRY: Any = None


def install(registry: Any) -> None:
    global _REJECTED, _DEGRADED, _INSTALL_REGISTRY
    from prometheus_client import Counter

    if _INSTALL_REGISTRY is registry and _REJECTED is not None:
        return
    try:
        _new_rejected = Counter(
            "grape_claim_rejected_total",
            "claim_by_tag rejections by runtime and reason (Issue #4219).",
            ["runtime_id", "reason"],
            registry=registry,
        )
        _new_degraded = Counter(
            "grape_claim_degraded_total",
            "Claims admitted while the engine probe status is degraded (Issue #4219).",
            ["runtime_id", "reason"],
            registry=registry,
        )
    except ValueError:
        return
    _REJECTED = _new_rejected
    _DEGRADED = _new_degraded
    _INSTALL_REGISTRY = registry


def _labels(metric: Any, runtime_id, reason: str):
    try:
        return metric.labels(runtime_id=str(int(runtime_id or 0)), reason=str(reason or "unknown"))
    except Exception:
        return None


def record_rejected(runtime_id, reason: str) -> None:
    if _REJECTED is None:
        return
    child = _labels(_REJECTED, runtime_id, reason)
    if child is None:
        return
    try:
        child.inc()
    except Exception:
        pass


def record_degraded(runtime_id, reason: str = "soft_probe_fail") -> None:
    if _DEGRADED is None:
        return
    child = _labels(_DEGRADED, runtime_id, reason)
    if child is None:
        return
    try:
        child.inc()
    except Exception:
        pass
