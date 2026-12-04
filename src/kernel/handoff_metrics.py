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
# 续跑编排结果（Issue #5425）：started / engine_no_resume / no_session /
# session_busy / status_not_active / requeue_failed。标签按枚举归一（未知 → skipped），
# 防 reason 直填导致基数爆炸。
RESUME_RESULTS = ("started", "engine_no_resume", "no_session", "session_busy",
                  "status_not_active", "requeue_failed", "skipped")

CHECK_TOTAL_METRIC = "grape_task_handoff_total"
ALERT_TOTAL_METRIC = "grape_handoff_alert_total"
RESUME_TOTAL_METRIC = "grape_handoff_resume_total"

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
                "resume": Counter(
                    RESUME_TOTAL_METRIC,
                    "Missing-handoff resume scheduling attempts by enum result "
                    "(started/engine_no_resume/no_session/session_busy/"
                    "status_not_active/requeue_failed).",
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


def observe_resume(result) -> str:
    """记录一次缺交接续跑编排结果，返回归一后的枚举值。"""
    r = _norm(result, RESUME_RESULTS)
    with _LOCK:
        for inst in _INSTALLS:
            inst["resume"].labels(result=r).inc()
    return r
