from __future__ import annotations

from typing import Any

_FLUSH: Any = None
_INSTALL_REGISTRY: Any = None


def install(registry: Any) -> None:
    global _FLUSH, _INSTALL_REGISTRY
    from prometheus_client import Counter

    if _INSTALL_REGISTRY is registry and _FLUSH is not None:
        return
    try:
        new_flush = Counter(
            "grape_im_seen_flush_total",
            "IM seen-message batch flush outcomes (Issue #7100).",
            ["outcome"],
            registry=registry,
        )
    except ValueError:
        return
    _FLUSH, _INSTALL_REGISTRY = new_flush, registry


def flush_inc(outcome: str, n: int = 1) -> None:
    if _FLUSH is not None:
        try:
            _FLUSH.labels(outcome=outcome).inc(n)
        except Exception:
            pass
