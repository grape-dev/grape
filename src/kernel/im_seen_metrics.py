"""IM seen-message 去重落库指标（Issue #7100 R3，架构闸 A13）。

热路径只把消息 id 记入进程内有界集合并入队，后台批量落库；落库失败会重排待写
下轮重试。此前失败静默、待写队列无上界，DB 长时间不可写时队列按消息速率增长
且运维侧不可见。收集器定义在 kernel（kernel 不依赖 domains），由 insight 域
registry 调 ``install(registry)`` 注入，口径与 ``runs_dedupe_metrics`` 一致。

    grape_im_seen_flush_total{outcome}  Counter
        flushed  成功落库的消息条数
        failed   落库失败的批次数
        dropped  待写队列超上界被丢弃的条数

标签基数有界：``outcome`` 取自固定枚举。install 前全部 no-op
（worker 包不带 prometheus_client 也能 import）。
"""
from __future__ import annotations

from typing import Any

_FLUSH: Any = None
_INSTALL_REGISTRY: Any = None


def install(registry: Any) -> None:
    """把 seen 落库指标注册到 prometheus_client CollectorRegistry（按 registry 幂等）。"""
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
    except ValueError:  # pragma: no cover - 同一 registry 重复注册（幂等）
        return
    _FLUSH, _INSTALL_REGISTRY = new_flush, registry


def flush_inc(outcome: str, n: int = 1) -> None:
    """seen 落库计数（install 前 no-op）。"""
    if _FLUSH is not None:
        try:
            _FLUSH.labels(outcome=outcome).inc(n)
        except Exception:  # noqa: BLE001 - 指标失败不影响业务路径
            pass