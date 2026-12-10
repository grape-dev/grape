"""交接校验指标（handoff guard）：可安装收集器 + 无副作用 observe。

新增的两段能力必须「可被 Grafana 巡检」，否则只能靠人翻日志：
- 自报完成时的交接判定结果（ok / not_required / missing / error）；
- 巡检侧交接异常告警的投递结果（sent / deferred / no_channel / failed）。

分层约束（与 `src/kernel/comment_metrics.py` 同口径）：
- kernel 不 import domains（check-arch R1 HARD）；
- `CollectorRegistry` 由 insight 域持有，这里只定义可安装收集器，
  由 `src/domains/insight/observability/__init__.py` 启动时 `install(registry)`；
- 未安装前所有 observe 是 no-op（worker 包不带 prometheus_client 也能 import）；
- 一个进程可注册进多个 registry（主控 /metrics 与测试各自 new 一个）。

标签取值全部为枚举常量（控制基数），不塞仓库名/任务 id/错误文本。
"""
from __future__ import annotations

import threading
from typing import Any

CHECK_RESULTS = ("ok", "not_required", "missing", "error")
ALERT_RESULTS = ("sent", "deferred", "no_channel", "failed")
#: Issue #5484：完成时点缺交接的处置结果（自动补派 outcome）
COMPENSATE_RESULTS = ("compensated", "idempotent", "disabled", "failed",
                      "skipped", "no_identity")
#: Issue #6407：出站派发准入结果（admitted / queued）。
RATE_LIMIT_RESULTS = ("admitted", "queued")
#: Issue #6407：下游取消收敛结果（枚举控制基数）。
DISPATCH_CANCEL_RESULTS = ("cancelled",)

CHECK_TOTAL_METRIC = "grape_task_handoff_total"
ALERT_TOTAL_METRIC = "grape_handoff_alert_total"
COMPENSATE_TOTAL_METRIC = "grape_completed_no_handoff_total"
RATE_LIMIT_TOTAL_METRIC = "grape_a2a_dispatch_rate_limit_total"
DISPATCH_CANCEL_TOTAL_METRIC = "grape_a2a_dispatch_cancel_total"

_LOCK = threading.Lock()
_INSTALLS: list[dict] = []


def install(registry: Any) -> bool:
    """把交接指标注册进 prometheus_client CollectorRegistry（按 registry 幂等）。

    返回 True 表示本次完成注册；同一 registry 二次调用返回 False。
    注册失败只降级为 no-op，不影响自报完成与巡检主流程。
    """
    with _LOCK:
        if any(inst["registry"] is registry for inst in _INSTALLS):
            return False
        try:
            from prometheus_client import Counter

            _inst = {
                "registry": registry,
                "check": Counter(
                    CHECK_TOTAL_METRIC,
                    "Task self-report handoff verdicts by enum result "
                    "(ok/not_required/missing/error).",
                    ["result"],
                    registry=registry,
                ),
                "alert": Counter(
                    ALERT_TOTAL_METRIC,
                    "Handoff anomaly alert deliveries by enum result "
                    "(sent/deferred/no_channel/failed).",
                    ["result"],
                    registry=registry,
                ),
                "compensate": Counter(
                    COMPENSATE_TOTAL_METRIC,
                    "Completed-without-handoff outcomes by enum result "
                    "(compensated/idempotent/disabled/failed/skipped/no_identity).",
                    ["result"],
                    registry=registry,
                ),
                "rate_limit": Counter(
                    RATE_LIMIT_TOTAL_METRIC,
                    "A2A outbound dispatch admissions by enum result "
                    "(admitted/queued).",
                    ["result"],
                    registry=registry,
                ),
                "dispatch_cancel": Counter(
                    DISPATCH_CANCEL_TOTAL_METRIC,
                    "A2A downstream dispatch cancellations by enum result "
                    "(cancelled).",
                    ["result"],
                    registry=registry,
                ),
            }
        except ValueError:  # pragma: no cover - 同一 registry 重复注册
            return False
        _INSTALLS.append(_inst)
        return True


def _norm(value, allowed: tuple[str, ...]) -> str:
    v = (value or "").strip().lower()
    return v if v in allowed else allowed[-1]


def observe_check(result) -> str:
    """记录一次自报完成的交接判定结果，返回归一后的枚举值。"""
    r = _norm(result, CHECK_RESULTS)
    with _LOCK:
        for inst in _INSTALLS:
            inst["check"].labels(result=r).inc()
    return r


def observe_alert(result) -> str:
    """记录一次交接异常告警的投递结果，返回归一后的枚举值。"""
    r = _norm(result, ALERT_RESULTS)
    with _LOCK:
        for inst in _INSTALLS:
            inst["alert"].labels(result=r).inc()
    return r


def observe_compensation(result) -> str:
    """记录一次「完成时点缺交接」的处置结果（Issue #5484），返回归一后的枚举值。"""
    r = _norm(result, COMPENSATE_RESULTS)
    with _LOCK:
        for inst in _INSTALLS:
            inst["compensate"].labels(result=r).inc()
    return r


def observe_rate_limit(result) -> str:
    """记录一次出站派发准入结果（Issue #6407）。"""
    r = _norm(result, RATE_LIMIT_RESULTS)
    with _LOCK:
        for inst in _INSTALLS:
            inst["rate_limit"].labels(result=r).inc()
    return r


def observe_dispatch_cancel(result) -> str:
    """记录一次下游派发取消（Issue #6407）。"""
    r = _norm(result, DISPATCH_CANCEL_RESULTS)
    with _LOCK:
        for inst in _INSTALLS:
            inst["dispatch_cancel"].labels(result=r).inc()
    return r
