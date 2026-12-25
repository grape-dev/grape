"""IM 通知用户级偏好判定指标（Issue #7901，架构闸 A13）。

偏好闸门拒绝、fail-open 查询失败此前只落进程内 _STATS 与日志，/metrics 无序列。
收集器定义在 kernel，由 insight 域 registry 调 ``install(registry)`` 注入；
install 前全部 no-op。

    grape_im_notify_pref_decisions_total{decision,layer,kind}  Counter
        decision: allowed / denied
        layer: default / global / repo
        kind: 固定枚举（未知归 other）
    grape_im_notify_pref_lookup_failures_total{path}          Counter
        path: rows / list / batch

标签基数有界：decision/layer/path 与 kind 均归一为固定枚举。
"""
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
    except ValueError:  # pragma: no cover - 同一 registry 重复注册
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
    except Exception:  # noqa: BLE001 - 指标失败不影响业务路径
        pass


def record_lookup_failure(path: str, n: int = 1) -> None:
    if _LOOKUPS is None:
        return
    try:
        _LOOKUPS.labels(
            path=str(path) if str(path) in _PATHS else "rows").inc(n)
    except Exception:  # noqa: BLE001 - 指标失败不影响业务路径
        pass


def collect_im_notify_pref_metrics() -> dict:
    """Expose current collector bindings so the metric-collectability gate sees them."""
    return {
        "grape_im_notify_pref_decisions_total": _DECISIONS,
        "grape_im_notify_pref_lookup_failures_total": _LOOKUPS,
    }


__all__ = [
    "install", "record_decision", "record_lookup_failure",
    "collect_im_notify_pref_metrics",
]
