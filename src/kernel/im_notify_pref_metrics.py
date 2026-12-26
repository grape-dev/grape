from __future__ import annotations

from typing import Any

_DECISIONS: Any = None
_LOOKUPS: Any = None
_INSTALL_REGISTRY: Any = None

_KINDS = frozenset({
    "task", "awaiting", "pending_review", "done", "error",
    "handoff_alert", "pipeline_failed", "stalled", "runtime_stalled",
    "runtime_blocked", "channel_unavailable",
})
_LAYERS = frozenset({"default", "global", "repo"})
_PATHS = frozenset({"rows", "list", "batch"})


def install(registry: Any) -> None:
    global _DECISIONS, _LOOKUPS, _INSTALL_REGISTRY
    from prometheus_client import Counter

    if _INSTALL_REGISTRY is registry and _DECISIONS is not None:
        return
    try:
        decisions = Counter("grape_im_notify_pref_decisions_total",
                            "IM notification user preference gate decisions (Issue #7901).",
                            ["decision", "layer", "kind"], registry=registry)
        lookups = Counter("grape_im_notify_pref_lookup_failures_total",
                          "IM notification preference lookup failures (fail-open).",
                          ["path"], registry=registry)
    except ValueError:
        return
    _DECISIONS, _LOOKUPS, _INSTALL_REGISTRY = decisions, lookups, registry


def record_decision(decision: str, layer: str, kind: str, n: int = 1) -> None:
    if _DECISIONS is None:
        return
    try:
        _DECISIONS.labels(
            decision=str(decision or "allowed"),
            layer=str(layer) if str(layer) in _LAYERS else "default",
            kind=str(kind) if str(kind) in _KINDS else "other",
        ).inc(n)
    except Exception:
        pass


def record_lookup_failure(path: str, n: int = 1) -> None:
    if _LOOKUPS is None:
        return
    try:
        _LOOKUPS.labels(
            path=str(path) if str(path) in _PATHS else "rows").inc(n)
    except Exception:
        pass


def collect_im_notify_pref_metrics() -> dict:
    return {
        "grape_im_notify_pref_decisions_total": _DECISIONS,
        "grape_im_notify_pref_lookup_failures_total": _LOOKUPS,
    }


__all__ = [
    "install", "record_decision", "record_lookup_failure",
    "collect_im_notify_pref_metrics",
]
