"""沙箱状态上报失败指标（Issue #4447）：可安装收集器 + 无副作用 record。

背景：云沙箱收尾 ``POST /api/runtime/tasks/{tid}/sandbox-status`` 因 ``issue_id`` /
``provider_id`` int/str 口径不一致必现 422，客户端只把失败吞成一条 WARNING 并
``return None``——整整一个窗口无人发现，沙箱终态丢失。

本模块把「sandbox-status 上报失败」升级为可按 HTTP status 维度聚合的计数指标；
日志侧由 client 打 ``sandbox_status_report_failed`` 结构化行 + task_messages，
多通道互不依赖。

分层约束（与 ``src/kernel/comment_metrics.py`` 同口径）：
- kernel 不 import domains（``scripts/check-arch.py`` R1）；
- ``CollectorRegistry`` 由 insight 域持有，这里只定义「可安装收集器」，
  由 ``src/domains/insight/observability/__init__.py`` 启动时 ``install(registry)``；
- 未安装时 record 是 no-op（worker 进程不暴露 /metrics，也不影响上报主流程）。
"""
from __future__ import annotations

import threading
from typing import Any

from src.kernel.config import log

FAILED_TOTAL_METRIC = "grape_sandbox_status_report_failed_total"
SETUP_FAILED_TOTAL_METRIC = "grape_sandbox_setup_failed_total"
SETUP_RETRY_EXHAUSTED_TOTAL_METRIC = "grape_sandbox_setup_retry_exhausted_total"
#: Issue #5400：容量预检排队超阈值（只告警不判死）与槽位释放唤醒计数
SETUP_QUEUED_LONG_TOTAL_METRIC = "grape_sandbox_setup_queued_long_total"
QUEUE_WAKEUP_TOTAL_METRIC = "grape_sandbox_queue_wakeup_total"
#: Issue #6924：provider 声明 max_sandboxes 大于真实池容量（声明有余量却仍 no_more_resource）
CAPACITY_INCONSISTENT_TOTAL_METRIC = "grape_sandbox_capacity_inconsistent_total"

_LOCK = threading.Lock()
#: 已注册的 registry 及其收集器：[{"registry", "failed", "setup_failed", "setup_exhausted"}]
_INSTALLS: list[dict] = []


def install(registry: Any) -> bool:
    """把 sandbox 相关计数器注册进 CollectorRegistry（按 registry 幂等）。"""
    with _LOCK:
        if any(inst["registry"] is registry for inst in _INSTALLS):
            return False
        try:
            from prometheus_client import Counter

            _inst = {
                "registry": registry,
                "failed": Counter(
                    FAILED_TOTAL_METRIC,
                    "Sandbox status report failures by HTTP status (0 = network/retries exhausted).",
                    ["status"],
                    registry=registry,
                ),
                # Issue #4449：建箱失败/重试耗尽计数（Prometheus 侧对应
                # deploy/alerts.yml 的 GrapeSandboxSetupFailed / GrapeSandboxSetupRetryExhausted；
                # 应用内告警求值仍走 agent_tasks.errors 的 SANDBOX_SETUP_STATS 条目）。
                "setup_failed": Counter(
                    SETUP_FAILED_TOTAL_METRIC,
                    "Cloud sandbox setup failures by reason and provider.",
                    ["reason", "provider"],
                    registry=registry,
                ),
                "setup_exhausted": Counter(
                    SETUP_RETRY_EXHAUSTED_TOTAL_METRIC,
                    "Cloud sandbox setup failures where the capacity retry budget was exhausted.",
                    ["reason", "provider"],
                    registry=registry,
                ),
                # Issue #5400：容量预检排队闭环——长排队（只告警不判死）与槽位释放唤醒。
                "queued_long": Counter(
                    SETUP_QUEUED_LONG_TOTAL_METRIC,
                    "Tasks queued past the long-queue threshold waiting for sandbox capacity "
                    "(alert only; task stays queued).",
                    ["provider"],
                    registry=registry,
                ),
                "queue_wakeup": Counter(
                    QUEUE_WAKEUP_TOTAL_METRIC,
                    "Earliest-queued task woken when a sandbox slot was released.",
                    ["provider"],
                    registry=registry,
                ),
                "capacity_inconsistent": Counter(
                    CAPACITY_INCONSISTENT_TOTAL_METRIC,
                    "Provider declared max_sandboxes exceeds real pool capacity "
                    "(declared room but no_more_resource).",
                    ["provider"],
                    registry=registry,
                ),
            }
        except ValueError:  # pragma: no cover - 同一 registry 重复注册
            return False
        _INSTALLS.append(_inst)
        return True


def _norm_status(status) -> str:
    """状态码归一为字符串标签；非法/缺失归 "0"（网络错误/重试耗尽）。"""
    try:
        code = int(status)
    except (TypeError, ValueError):
        return "0"
    return str(code if code >= 0 else 0)


def record_failure(status=0) -> None:
    """记录一次 sandbox-status 上报失败（未安装指标时 no-op，绝不抛）。"""
    label = _norm_status(status)
    with _LOCK:
        for inst in _INSTALLS:
            try:
                inst["failed"].labels(status=label).inc()
            except Exception as _e:  # pragma: no cover - 指标不得影响主流程
                log.debug(f"sandbox_status_metrics.record_failure skipped: {_e}")


def record_setup_failure(reason: Any = "", provider: Any = "", exhausted: bool = False) -> None:
    """记录一次云沙箱建箱失败（Issue #4449；未安装指标时 no-op，绝不抛）。

    标签归一为字符串；`exhausted=True` 表示该次失败即容量退避预算耗尽终态。
    """
    _reason = str(reason or "other")
    _provider = str(provider or "")
    with _LOCK:
        for inst in _INSTALLS:
            try:
                inst["setup_failed"].labels(reason=_reason, provider=_provider).inc()
                if exhausted:
                    inst["setup_exhausted"].labels(reason=_reason, provider=_provider).inc()
            except Exception as _e:  # pragma: no cover - 指标不得影响主流程
                log.debug(f"sandbox_status_metrics.record_setup_failure skipped: {_e}")

def record_queued_long(provider: Any = "") -> None:
    """记录一次「排队超阈值」告警（Issue #5400；未安装指标时 no-op，绝不抛）。"""
    _provider = str(provider or "")
    with _LOCK:
        for inst in _INSTALLS:
            try:
                inst["queued_long"].labels(provider=_provider).inc()
            except Exception as _e:  # pragma: no cover - 指标不得影响主流程
                log.debug(f"sandbox_status_metrics.record_queued_long skipped: {_e}")


def record_queue_wakeup(provider: Any = "") -> None:
    """记录一次槽位释放唤醒（Issue #5400；未安装指标时 no-op，绝不抛）。"""
    _provider = str(provider or "")
    with _LOCK:
        for inst in _INSTALLS:
            try:
                inst["queue_wakeup"].labels(provider=_provider).inc()
            except Exception as _e:  # pragma: no cover - 指标不得影响主流程
                log.debug(f"sandbox_status_metrics.record_queue_wakeup skipped: {_e}")


def record_capacity_inconsistent(provider: Any = "") -> None:
    """记录一次「声明容量 > 真实池容量」不一致（Issue #6924；未安装指标时 no-op）。"""
    _provider = str(provider or "")
    with _LOCK:
        for inst in _INSTALLS:
            try:
                inst["capacity_inconsistent"].labels(provider=_provider).inc()
            except Exception as _e:  # pragma: no cover - 指标不得影响主流程
                log.debug(f"sandbox_status_metrics.record_capacity_inconsistent skipped: {_e}")
