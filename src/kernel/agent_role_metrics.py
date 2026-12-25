"""to_role 别名命中计数指标（Issue #7965）。

收集器定义在 kernel（kernel 不依赖 domains），由 insight 域 registry 调
``install(registry)`` 注入，按 registry 缓存并支持多 registry 实例。
install 前全部 no-op，worker 包不带 prometheus_client 也能 import。
"""
from __future__ import annotations

import logging
import threading
from typing import Any

log = logging.getLogger(__name__)

_LOCK = threading.Lock()
_INSTALLS: list[dict] = []


def install(registry: Any) -> None:
    """把别名命中计数器注册进 CollectorRegistry（按 registry 幂等）。"""
    with _LOCK:
        if any(item["registry"] is registry for item in _INSTALLS):
            return
        try:
            from prometheus_client import Counter
        except ImportError:  # pragma: no cover - worker packages may omit it
            return
        try:
            counter = Counter(
                "grape_agent_roles_alias_hits_total",
                "to_role legacy alias hits by alias and canonical role (Issue #7965).",
                ["alias", "role"],
                registry=registry,
            )
        except ValueError:  # pragma: no cover - 同一 registry 重复注册
            return
        _INSTALLS.append({"registry": registry, "counter": counter})


def alias_hit_inc(alias: str, role: str) -> None:
    """别名命中计数（install 前 no-op）。"""
    with _LOCK:
        counters = [item["counter"] for item in _INSTALLS]
    for counter in counters:
        try:
            counter.labels(alias=alias, role=role).inc()
        except Exception as exc:  # noqa: BLE001 - 指标失败不影响业务路径
            log.debug("agent_role metric inc skipped: %s", type(exc).__name__)