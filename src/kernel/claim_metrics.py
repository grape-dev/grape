"""claim 闸门指标：拒绝原因分布 + 降级放行量。

两个 Counter（定义在 kernel，由 insight registry 调 ``install(registry)`` 注入）：
``grape_claim_rejected_total{runtime_id,reason}`` 拒绝次数；
``grape_claim_degraded_total{runtime_id,reason}`` 降级放行次数。

``runtime_id`` 为整数行 id，``reason`` 取固定枚举（含 ``sandbox_capacity`` /
``provider_validation`` / ``stale_*`` 等），标签基数有界。``sandbox_capacity``
是背压信号（任务保持 queued 等槽位），不是引擎故障。install 前全部 no-op
（worker 包不带 prometheus_client 也可 import）。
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
