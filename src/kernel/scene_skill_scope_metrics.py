"""scene_skill_scope 查询异常计数（Issue #6795）。

背景（生产实况）：全局 db_lock 超时期间 ``scene_skill_scope: lookup failed
(policy=deny)`` 约 167 条/小时刷屏、7 场景全节点被记 skill_unresolvable，
A2A 派发批量 409——该状态此前只能靠 grep 日志推断，没有计数器。

本模块提供一个计数器（收集器定义在 kernel：kernel 不依赖 domains，由 insight
域的 registry 调 ``install(registry)`` 注入，口径与 ``claim_metrics`` /
``db_lock_metrics`` 一致）：

    grape_scene_skill_scope_db_error_total{policy}  Counter  scope 查询异常次数

``policy`` 取自固定枚举（``deny`` / ``allow``）= 异常发生时的生效策略
（``on_error`` 或瞬时通道 ``on_transient``）：``deny`` 条目意味着派发被
fail-closed 拒绝（DB 抖动期应趋近 0，持续非零 → 告警）；``allow`` 条目是
降级放行（可观测降级流量）。标签基数有界。

install 前全部 no-op（worker 包不带 prometheus_client 也能 import）。
"""
from __future__ import annotations

from typing import Any

# ===== 收集器（install 前为 None，调用点全部 no-op）=====

_DB_ERROR: Any = None
_INSTALL_REGISTRY: Any = None


def install(registry: Any) -> None:
    """把 scene_skill_scope 查询异常计数注册到 CollectorRegistry（按 registry 幂等）。

    同一 registry 二次调用捕获 ``ValueError`` 直接返回（保留已绑定的收集器）；
    换一个 registry（测试里常见）则重新绑定，避免旧 registry 的计数继续被读
    （与 ``claim_metrics.install`` 同口径）。
    """
    global _DB_ERROR, _INSTALL_REGISTRY
    from prometheus_client import Counter

    if _INSTALL_REGISTRY is registry and _DB_ERROR is not None:
        return
    try:
        _new = Counter(
            "grape_scene_skill_scope_db_error_total",
            "scene_skill_scope lookup exceptions by effective policy (Issue #6795).",
            ["policy"],
            registry=registry,
        )
    except ValueError:  # pragma: no cover - 同一 registry 重复注册（幂等）
        return
    _DB_ERROR = _new
    _INSTALL_REGISTRY = registry


def record_db_error(policy: str) -> None:
    """记一次 scope 查询异常（按生效策略 deny/allow 计数）。"""
    if _DB_ERROR is None:
        return
    try:
        _DB_ERROR.labels(policy=str(policy) if policy in ("deny", "allow")
                         else "deny").inc()
    except Exception:
        pass
