from __future__ import annotations

from typing import Any

_KINDS = ("wrapper_identity_mismatch", "skill_materialize_timeout", "cgroup_attach_failed")

_FAULT: Any = None


def install(registry: Any) -> None:
    global _FAULT
    if _FAULT is not None:
        return
    from prometheus_client import Counter
    _FAULT = Counter(
        "grape_batch_fault_total",
        "Runtime fault surfaces: wrapper identity mismatch, skill materialize timeout, XFF fail-closed",
        ["kind", "detail"], registry=registry)


def fault_inc(kind: str, detail: str = "", amount: int = 1) -> None:
    if _FAULT is None or kind not in _KINDS:
        return
    try:
        _FAULT.labels(kind=kind, detail=detail).inc(amount)
    except Exception:
        pass
