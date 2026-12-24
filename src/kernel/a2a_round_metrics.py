"""A2A 同轮去重 / 取代计数（Issue #7178）。

此前同轮复用与 supersede 只有 ``log.info``，/metrics 上没有任何序列，线上无法
回答「这一版去重实际命中多少、取代了多少」。本模块提供两个计数器：

    grape_a2a_dedup_hit_total{path}   同轮复用命中（path = handoff / next_hop）
    grape_a2a_superseded_total{reason} 旧在途事件被取代（reason 取固定枚举）

收集器定义在 kernel（kernel 不依赖 domains），由 insight 域的 registry 调
``install(registry)`` 注入，口径与 ``claim_metrics`` / ``runs_dedupe_metrics``
一致。install 前全部 no-op，worker 包不带 prometheus_client 也能 import。
"""
from __future__ import annotations

from typing import Any

_DEDUP: Any = None
_SUPERSEDED: Any = None
_INSTALL_REGISTRY: Any = None


def install(registry: Any) -> None:
    """把两个计数器注册进 CollectorRegistry（按 registry 幂等）。"""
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
    except ValueError:  # pragma: no cover - 同一 registry 重复注册（幂等）
        return
    _DEDUP, _SUPERSEDED, _INSTALL_REGISTRY = _new_dedup, _new_superseded, registry


def dedup_hit_inc(path: str, n: int = 1) -> None:
    """同轮复用命中计数（install 前 no-op）。"""
    if _DEDUP is not None:
        try:
            _DEDUP.labels(path=path or "unknown").inc(n)
        except Exception:  # noqa: BLE001 - 指标失败不影响业务路径
            pass


def superseded_inc(reason: str, n: int = 1) -> None:
    """旧事件被取代计数（install 前 no-op）。"""
    if _SUPERSEDED is not None:
        try:
            _SUPERSEDED.labels(reason=reason or "unknown").inc(n)
        except Exception:  # noqa: BLE001 - 指标失败不影响业务路径
            pass