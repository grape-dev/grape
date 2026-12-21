"""runtime 引擎 Prometheus Counter 的单一 lazy 注册/递增入口（A13）。

`prometheus_client` 延迟导入：worker 包不带该依赖，注册失败由调用方降级
（Counter=None），健康分/重注册主链路不受影响。重导入按 registry 锚点复用同一
实例，避免 `DuplicateTimeseries`；指标名与标签集仍留在各业务模块。

调用方约定：`register()` 抛出的异常由调用方捕获并 `log.warning` 后降级为 None；
`increment()` 自带降级记录，调用方不再包一层 `except`。
"""
from __future__ import annotations

import logging

log = logging.getLogger(__name__)


def register(anchor: str, name: str, doc: str, labels=None):
    """返回 registry 内的同名 Counter；锚点已在 registry 上则复用该实例。"""
    from src.domains.insight import public as obs_public
    registry = obs_public.prometheus_registry()
    existing = getattr(registry, anchor, None)
    if existing is not None:
        return existing
    from prometheus_client import Counter
    counter = Counter(name, doc, labels or [], registry=registry)
    try:
        setattr(registry, anchor, counter)
    except Exception as e:  # noqa: BLE001 — 锚点未缓存只影响下次重导入复用
        log.debug(f"prometheus counter anchor {anchor} not cached: {type(e).__name__}: {e}")
    return counter


def increment(counter, **labels) -> None:
    """标签递增；Counter 降级为 None 或标签/registry 异常时只记录，不阻断业务。"""
    if counter is None:
        return
    try:
        counter.labels(**labels).inc()
    except Exception as e:  # noqa: BLE001
        log.debug(f"prometheus counter increment skipped: {type(e).__name__}: {e}")