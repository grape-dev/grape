from __future__ import annotations

from typing import Any

_DEDUP: Any = None
_SUPERSEDED: Any = None
_INSTALL_REGISTRY: Any = None


def install(registry: Any) -> None:
    global _DEDUP, _SUPERSEDED, _INSTALL_REGISTRY
    from prometheus_client import Counter

    if _INSTALL_REGISTRY is registry and _DEDUP is not None:
        return
    try:
        _new_dedup = Counter(
            "grape_a2a_dedup_hit_total",
            "A2A same-round dedup reuse hits (Issue #7178).",
            ["path"],
            registry=registry,
        )
        _new_superseded = Counter(
            "grape_a2a_superseded_total",
            "A2A in-flight events superseded by a new round (Issue #7178).",
            ["reason"],
            registry=registry,
        )
    except ValueError:
        return
    _DEDUP, _SUPERSEDED, _INSTALL_REGISTRY = _new_dedup, _new_superseded, registry


def dedup_hit_inc(path: str, n: int = 1) -> None:
    if _DEDUP is not None:
        try:
            _DEDUP.labels(path=path or "unknown").inc(n)
        except Exception:
            pass


def superseded_inc(reason: str, n: int = 1) -> None:
    if _SUPERSEDED is not None:
        try:
            _SUPERSEDED.labels(reason=reason or "unknown").inc(n)
        except Exception:
            pass
