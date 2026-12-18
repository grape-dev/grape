"""CloudWAF 拦截（HTTP 418）环境阻断指标（Issue #6849）。

worker 上报工具结果时，若内容命中 CloudWAF 自定义规则，入口返回 418。旧链路把它
当批次级 4xx 拆批重发（内容型拦截拆批无效，每一半仍命中同一规则），最后以
``dropped`` 占位静默吞掉——任务的执行日志缺失，任务仍算「完成」，无人察觉。

本模块把拦截登记为可按状态码聚合的环境阻断计数：

    grape_waf_blocked_total{status, source}   Counter

分层约束（与 ``src/kernel/provider_empty_metrics.py`` 同口径）：
- kernel 不 import domains（``scripts/check-arch.py`` R1）；
- ``CollectorRegistry`` 由 insight 域持有，``src/domains/insight/observability/__init__.py``
  启动时 ``install(registry)``；
- worker 包不带 prometheus_client，未安装前 record 是 no-op，不影响上报主流程；
- 标签取值归一为固定低基数枚举（status 取 HTTP 码，source 取上报通道名）。
"""
from __future__ import annotations

import logging
import threading
from typing import Any

WAF_BLOCKED_TOTAL_METRIC = "grape_waf_blocked_total"

_log = logging.getLogger("devops-bot")

_LOCK = threading.Lock()
#: 已注册的 registry 及其收集器：[{"registry", "counter"}]
_INSTALLS: list[dict] = []


def install(registry: Any) -> bool:
    """把 WAF 拦截计数器注册进 CollectorRegistry（按 registry 幂等）。

    返回 True 表示本次完成注册；同一 registry 二次调用返回 False。
    注册失败（重名 / prometheus 缺失）降级为 no-op，不影响上报主流程。
    """
    with _LOCK:
        if any(inst["registry"] is registry for inst in _INSTALLS):
            return False
        try:
            from prometheus_client import Counter

            counter = Counter(
                WAF_BLOCKED_TOTAL_METRIC,
                "Runtime reports blocked by CloudWAF (HTTP 418) by status and source.",
                ["status", "source"],
                registry=registry,
            )
        except Exception as _e:  # pragma: no cover - prometheus 缺失 / 重复注册
            _log.debug(f"waf_blocked_metrics: install skipped: {_e}")
            return False
        _INSTALLS.append({"registry": registry, "counter": counter})
        return True


def _norm_status(status) -> str:
    try:
        code = int(status)
    except (TypeError, ValueError):
        return "418"
    return str(code if code > 0 else 418)


def record_waf_blocked(status=418, source="messages", *, count: int = 1,
                       task_id: str = "", hint: str = "") -> None:
    """登记一次 CloudWAF 拦截（未安装收集器时 no-op，绝不抛）。

    ``count`` 是本批被拦的消息条数；计数器按次累加，日志保留条数与命中线索供
    worker 日志侧定位。``hint`` 只放响应头/规则摘要，不放被拦内容。
    """
    label_status = _norm_status(status)
    label_source = str(source or "messages").strip() or "messages"
    _n = max(int(count or 1), 1)
    with _LOCK:
        for inst in _INSTALLS:
            try:
                inst["counter"].labels(
                    status=label_status, source=label_source).inc(_n)
            except Exception as _e:  # pragma: no cover - 指标不得影响主流程
                _log.debug(f"waf_blocked_metrics: counter inc failed: {_e}")
    _log.warning(
        f"waf_blocked: task={task_id or '-'} status={label_status} "
        f"source={label_source} count={_n} hint={str(hint or '')[:160]}")
