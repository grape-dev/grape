from __future__ import annotations

import threading
from typing import Any

ENSURE_FAILED_TOTAL_METRIC = "grape_task_conversation_ensure_failed_total"

REASONS = ("duplicate_unresolved",)

_LOCK = threading.Lock()
_INSTALLS: list[dict] = []


def install(registry: Any) -> bool:
    with _LOCK:
        if any(inst["registry"] is registry for inst in _INSTALLS):
            return False
        try:
            from prometheus_client import Counter
            counter = Counter(
                ENSURE_FAILED_TOTAL_METRIC,
                "Task conversation get-or-create failures that stayed unresolved "
                "after duplicate-key detection, by enum reason.",
                ["reason"],
                registry=registry,
            )
        except ValueError:
            return False
        _INSTALLS.append({"registry": registry, "failed": counter})
        return True


def _norm_reason(reason) -> str:
    r = (reason or "").strip().lower()
    return r if r in REASONS else "duplicate_unresolved"


def observe_unresolved(reason: str = "duplicate_unresolved") -> str:
    r = _norm_reason(reason)
    with _LOCK:
        for inst in _INSTALLS:
            inst["failed"].labels(reason=r).inc()
    return r


def reset() -> None:
    with _LOCK:
        _INSTALLS.clear()
