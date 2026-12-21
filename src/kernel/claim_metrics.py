"""claim 闸门指标：拒绝原因分布 + 降级放行量（Issue #4219）。

背景（2026-11-24 现场）：本机直连引擎一次探活失败 → `claim_by_tag` 的
「has no verified executor」拒绝在每个候选评估点上打一条 WARNING，10 分钟
刷 2,353 条；同时**完全没有计数器**——「在线但不可认领」这种状态只能靠 grep
日志推断，控制台/巡检都看不见。

本模块提供两个计数器（收集器定义在 kernel：kernel 不依赖 domains，由 insight 域的
registry 调 ``install(registry)`` 注入，口径与 ``src/kernel/db_lock_metrics.py`` /
``src/kernel/comment_metrics.py`` 一致）：

    grape_claim_rejected_total{runtime_id,reason}   Counter  认领闸门拒绝次数
    grape_claim_degraded_total{runtime_id,reason}   Counter  降级（软探活失败未达阈值）
                                                             状态下仍放行认领的次数

标签基数有界：``runtime_id`` 是整数行 id，``reason`` 取自固定枚举
（``not_installed`` / ``probe_pending`` / ``probe_failed`` / ``spawn_failed`` /
``degraded_denied`` / ``model_unreachable`` / ``backend_unavailable`` /
``backend_degraded`` / ``unhealthy`` / ``no_executor`` / ``sandbox_capacity`` /
``stale_activity_unreadable`` / ``stale_probe_unreadable`` /
``stale_cwd_unreadable`` / ``stale_backend_unresolved``）。
其中 ``sandbox_capacity``（Issue #4814）表示「云沙箱引擎的 provider 容量已满，
本轮不认领」——它是背压信号，不是引擎故障：任务保持 queued，等 provider 腾出槽位。
``stale_*``（Issue #7651）是 stale dispatched 回收的 fail-closed 跳过原因：活跃度、
进程探测、cwd 或 backend 任一无法确认时本轮不回收，旧引擎仍在跑时不与新旧并跑。

install 前全部 no-op（worker 包不带 prometheus_client 也能 import）。
"""
from __future__ import annotations

from typing import Any

# ===== 收集器（install 前为 None，调用点全部 no-op）=====

_REJECTED: Any = None
_DEGRADED: Any = None
_INSTALL_REGISTRY: Any = None


def install(registry: Any) -> None:
    """把 claim 闸门指标注册到 prometheus_client CollectorRegistry（按 registry 幂等）。

    同一 registry 二次调用捕获 ``ValueError`` 直接返回（保留已绑定的收集器）；
    换一个 registry（测试里常见）则重新绑定两个收集器，避免旧 registry 的计数
    继续被读到（与 ``db_lock_metrics.install`` 同口径）。
    """
    global _REJECTED, _DEGRADED, _INSTALL_REGISTRY
    from prometheus_client import Counter

    if _INSTALL_REGISTRY is registry and _REJECTED is not None:
        return
    try:
        _new_rejected = Counter(
            "grape_claim_rejected_total",
            "claim_by_tag rejections by runtime and reason (Issue #4219).",
            ["runtime_id", "reason"],
            registry=registry,
        )
        _new_degraded = Counter(
            "grape_claim_degraded_total",
            "Claims admitted while the engine probe status is degraded (Issue #4219).",
            ["runtime_id", "reason"],
            registry=registry,
        )
    except ValueError:  # pragma: no cover - 同一 registry 重复注册（幂等）
        return
    _REJECTED = _new_rejected
    _DEGRADED = _new_degraded
    _INSTALL_REGISTRY = registry


def _labels(metric: Any, runtime_id, reason: str):
    try:
        return metric.labels(runtime_id=str(int(runtime_id or 0)), reason=str(reason or "unknown"))
    except Exception:
        return None


def record_rejected(runtime_id, reason: str) -> None:
    """记一次「认领闸门拒绝」（每次拒绝都计数，与日志限流无关）。"""
    if _REJECTED is None:
        return
    child = _labels(_REJECTED, runtime_id, reason)
    if child is None:
        return
    try:
        child.inc()
    except Exception:
        pass


def record_degraded(runtime_id, reason: str = "soft_probe_fail") -> None:
    """记一次「降级状态下放行认领」（可认领但降权，需运维可见）。"""
    if _DEGRADED is None:
        return
    child = _labels(_DEGRADED, runtime_id, reason)
    if child is None:
        return
    try:
        child.inc()
    except Exception:
        pass
