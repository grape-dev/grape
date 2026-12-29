"""探活 404 熔断观测（Issue #6822）。

本模块只做观测，不参与判定：

- ``probe_stale_fuse_total``：熔断命中次数（Counter）；
- ``probe_stale_pending``：当前待 owner 处理的不可达托管仓数（Gauge）。

分层约束：kernel 不 import domains（scripts/check-arch.py R1 HARD），因此这里只
定义可安装收集器，由 ``src/domains/insight/observability/__init__.py`` 启动时
``install``。未安装时为 no-op，不影响探活主流程（与 ``repo_bot_observability``
/ ``obs_metrics`` 同口径）。
"""
from __future__ import annotations

import logging
log = logging.getLogger(__name__)

from typing import Any

_INSTALLED: dict[int, tuple] = {}


def install(registry: Any) -> None:
    """把熔断计数与待处理数指标幂等注册进给定 registry。"""
    key = id(registry)
    if key in _INSTALLED:
        return
    try:
        from prometheus_client import Counter, Gauge
    except Exception:
        return
    counter = None
    gauge = None
    try:
        counter = Counter(
            "probe_stale_fuse_total",
            "Probe stale safety-fuse hits (a round with more unreachable repos than the configured batch).",
            registry=registry,
        )
    except ValueError:
        log.debug("suppressed exception")
    try:
        gauge = Gauge(
            "probe_stale_pending",
            "Unreachable managed repos awaiting owner action after the last probe round.",
            registry=registry,
        )
    except ValueError:
        log.debug("suppressed exception")
    _INSTALLED[key] = (registry, counter, gauge)


def set_pending(pending: int) -> None:
    """刷新当前待处理 stale 数（未安装指标时 no-op）。"""
    value = max(0, int(pending or 0))
    for _registry, _counter, gauge in _INSTALLED.values():
        if gauge is not None:
            gauge.set(value)


def observe_fuse(pending: int) -> None:
    """记录一次熔断命中并上报当前待处理数（未安装指标时 no-op）。"""
    value = max(0, int(pending or 0))
    for _registry, counter, gauge in _INSTALLED.values():
        if counter is not None:
            counter.inc()
        if gauge is not None:
            gauge.set(value)
