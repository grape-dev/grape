"""Critical-path swallowed exception counter for runtime domains."""
from __future__ import annotations

from typing import Any

SWALLOW_TOTAL_METRIC = "grape_runtime_swallowed_exception_total"
_COUNTER: Any = None


def install(registry: Any) -> None:
    global _COUNTER
    if _COUNTER is not None:
        return
    from prometheus_client import Counter
    _COUNTER = Counter(
        SWALLOW_TOTAL_METRIC,
        "Swallowed exceptions on runtime critical paths by site.",
        ["site"],
        registry=registry,
    )


def record_swallowed(site: str) -> None:
    if _COUNTER is None:
        return
    try:
        _COUNTER.labels(site=site).inc()
    except Exception:  # noqa: BLE001 - metrics emission must not affect main path
        pass
