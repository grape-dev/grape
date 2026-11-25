"""claim 磁盘派发预检指标（Issue #4374）。

``grape_claim_skip_disk_total{host,reason}``：盘满/清理失败的节点被 claim 守卫
跳过（或陈旧上报 fail-open）时的计数。没有这条指标，摘流行为只能靠日志 grep，
「为什么任务一直 queued」无法从 /metrics 解释。

分层约束（与 ``comment_metrics.py`` 同口径）：kernel 不 import domains；collector
由 insight 域 ``/metrics`` registry 安装，未安装时 observe 是 no-op，runtime
engine 的 claim 路径可直接调用而不引入反向依赖。

reason 限枚举（控制标签基数）：low_avail / low_inode / stale / cleanup_failed。
host 用 worker 凭据名（节点级，基数由设备数决定）。
"""
from __future__ import annotations

import threading
from typing import Any

SKIP_REASONS = ("low_avail", "low_inode", "stale", "cleanup_failed")
SKIP_TOTAL_METRIC = "grape_claim_skip_disk_total"

_LOCK = threading.Lock()
_INSTALLS: list[dict] = []


def install(registry: Any) -> bool:
    """把指标注册进 prometheus_client CollectorRegistry（按 registry 幂等）。"""
    with _LOCK:
        if any(inst["registry"] is registry for inst in _INSTALLS):
            return False
        try:
            from prometheus_client import Counter

            _inst = {
                "registry": registry,
                "skipped": Counter(
                    SKIP_TOTAL_METRIC,
                    "Claim attempts skipped/observed by the disk capacity guard "
                    "(reason: low_avail/low_inode/stale/cleanup_failed).",
                    ["host", "reason"],
                    registry=registry,
                ),
            }
        except ValueError:  # pragma: no cover - 同一 registry 重复注册
            return False
        _INSTALLS.append(_inst)
        return True


def _norm_reason(reason) -> str:
    r = (reason or "").strip().lower()
    return r if r in SKIP_REASONS else "unknown"


def observe_skip(host: str = "", reason: str = "") -> str:
    """记录一次磁盘守卫命中，返回归一后的 reason（host 缺省 unknown）。"""
    r = _norm_reason(reason)
    h = str(host or "").strip() or "unknown"
    with _LOCK:
        for inst in _INSTALLS:
            inst["skipped"].labels(host=h, reason=r).inc()
    return r