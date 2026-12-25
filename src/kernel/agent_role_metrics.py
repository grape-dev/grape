"""to_role 别名命中计数指标（Issue #7965）。

收集器定义在 kernel（kernel 不依赖 domains），由 insight 域 registry 调
``install(registry)`` 注入，口径与 ``a2a_round_metrics`` 一致。
install 前全部 no-op，worker 包不带 prometheus_client 也能 import。
"""
from __future__ import annotations

from typing import Any

_ALIAS_HITS: Any = None
_INSTALL_REGISTRY: Any = None


def install(registry: Any) -> None:
    """把别名命中计数器注册进 CollectorRegistry（按 registry 幂等）。"""
    global _ALIAS_HITS, _INSTALL_REGISTRY
    from prometheus_client import Counter

    if _INSTALL_REGISTRY is registry and _ALIAS_HITS is not None:
        return
    try:
        _new = Counter(
            "grape_agent_roles_alias_hits_total",
            "to_role legacy alias hits by alias and canonical role (Issue #7965).",
            ["alias", "role"],
            registry=registry,
        )
    except ValueError:  # pragma: no cover - 同一 registry 重复注册（幂等）
        return
    _ALIAS_HITS, _INSTALL_REGISTRY = _new, registry


def alias_hit_inc(alias: str, role: str) -> None:
    """别名命中计数（install 前 no-op）。"""
    if _ALIAS_HITS is not None:
        try:
            _ALIAS_HITS.labels(alias=alias, role=role).inc()
        except Exception:  # noqa: BLE001 - 指标失败不影响业务路径
            pass