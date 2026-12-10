"""provider 空响应可观测指标（Issue #6445）。

新增的失败类别（provider 返回空内容 no content / no tool calls）此前只落进程内
计数器 + 固定签名 ERROR 日志，/metrics 采集面没有该类别序列，运维只能事后 grep
日志。本模块把空响应登记为可巡检计数器：

    grape_provider_empty_response_total{engine,outcome}   Counter

分层约束（与 `src/kernel/handoff_metrics.py` 同口径）：
- kernel 不 import domains（check-arch R1 HARD），这里只定义可安装收集器；
- `CollectorRegistry` 由 insight 域持有，`src/domains/insight/observability/__init__.py`
  启动时 `install(registry)`；
- 未安装前 record 是 no-op（worker 包不带 prometheus_client 也能 import）；
- 标签取值归一为固定枚举，避免自建实例名抬高基数。
"""
from __future__ import annotations

import logging
import threading
from typing import Any

PROVIDER_EMPTY_RESPONSE_METRIC = "grape_provider_empty_response_total"

_log = logging.getLogger("devops-bot")

_LOCK = threading.Lock()
#: 已注册的 registry 及其收集器：[{"registry", "counter"}]
_INSTALLS: list[dict] = []


def install(registry: Any) -> bool:
    """把 provider 空响应指标注册进 prometheus_client CollectorRegistry（按 registry 幂等）。

    返回 True 表示本次完成注册；同一 registry 二次调用返回 False。
    注册失败（重名 / prometheus 缺失）只降级为 no-op，不影响恢复主流程。
    """
    with _LOCK:
        if any(inst["registry"] is registry for inst in _INSTALLS):
            return False
        try:
            from prometheus_client import Counter

            counter = Counter(
                PROVIDER_EMPTY_RESPONSE_METRIC,
                "Provider empty response failures by engine and outcome.",
                ["engine", "outcome"],
                registry=registry,
            )
        except Exception as _e:  # pragma: no cover - prometheus 缺失 / 重复注册
            _log.debug(f"provider_empty_metrics: install skipped: {_e}")
            return False
        _INSTALLS.append({"registry": registry, "counter": counter})
        return True


def _norm(value, default: str) -> str:
    v = str(value or "").strip()
    return v if v else default


def record_provider_empty_response(reason: str = "", *, task_id: str = "",
                                   engine: str = "", tool_count: int = 0,
                                   outcome: str = "") -> None:
    """登记一次 provider 空响应（计数器 +1 并打固定签名 ERROR 日志）。

    未安装收集器时计数器为 no-op，日志仍照常输出供日志面检索。
    """
    engine_label = _norm(engine, "unknown")
    outcome_label = _norm(outcome, "empty_response")
    with _LOCK:
        for inst in _INSTALLS:
            try:
                inst["counter"].labels(
                    engine=engine_label, outcome=outcome_label).inc()
            except Exception as _e:  # pragma: no cover - prometheus 版本差异
                _log.debug(f"provider_empty_metrics: counter inc failed: {_e}")
    _log.error(
        f"provider_empty_response: task={task_id or '-'} "
        f"engine={engine_label} outcome={outcome_label} "
        f"tool_count={int(tool_count or 0)} "
        f"reason={str(reason or '')[:240]}")
