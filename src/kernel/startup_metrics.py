from __future__ import annotations

from typing import Any

_DEGRADED: Any = None


def install(registry: Any) -> None:
    global _DEGRADED
    if _DEGRADED is not None:
        return
    try:
        from prometheus_client import Counter
    except Exception:
        return
    try:
        _DEGRADED = Counter(
            "grape_startup_degraded",
            "Startup-phase degradations, split by expected ordering and real failures.",
            ["component", "reason"],
            registry=registry,
        )
    except ValueError:
        pass


def record_startup_degraded(component: str, reason: str) -> None:
    if _DEGRADED is None:
        return
    try:
        _DEGRADED.labels(component=str(component or ""),
                         reason=str(reason or "")).inc()
    except Exception:
        pass


def _reset_for_tests() -> None:
    global _DEGRADED
    _DEGRADED = None
