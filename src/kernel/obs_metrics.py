"""OBS 操作失败/时延观测指标（Issue #4413 S6）。

背景：2026-11-25 17:31–18:03 四台主控并发 OBS 403，技能上传/更新 50 次全 502、
附件预上传 4 次 500、技能门禁阻断 52 次，但 `/metrics` 上没有任何 OBS 操作失败序列
——「看不见」导致 32 分钟无人定位。本模块把存储层的非 2xx 变成可巡检计数：

- ``grape_obs_op_failures_total{op,status,kind}``：每个 OBS 操作失败一次 +1；
  ``kind`` 与 ``storage.classify_storage_status`` 同口径（denied/missing/upstream/error）；
- ``grape_obs_op_duration_seconds{op}``：每个操作时延直方图，其 ``_count`` 即该 op 的
  请求总数——5 分钟失败率的分母取它，不需要额外维护 total 计数器。

分层约束（与 ``src/kernel/gsb/issue_card_metrics.py`` / ``comment_metrics.py`` 同口径）：
- kernel 不 import domains（``scripts/check-arch.py`` R1 HARD），因此本模块只定义
  「可安装收集器」，由 ``src/domains/insight/observability/__init__.py`` 启动时 ``install``；
- 未安装时 ``observe_*`` 是 no-op（worker 进程不暴露 /metrics，也不影响主流程）；
- ``op`` / ``kind`` 限固定枚举、``status`` 归一为三位码或 ``other``，避免自建实例名抬高基数。
"""
from __future__ import annotations

import logging
import threading
from typing import Any

FAILURES_METRIC = "grape_obs_op_failures_total"
DURATION_METRIC = "grape_obs_op_duration_seconds"

#: 与 src.kernel.config 同一 logger（stdlib 单例，同名字即同对象）；指标失败仅降噪留痕。
_log = logging.getLogger("devops-bot")

#: op 标签固定枚举（新增 op 必须在此登记，控制基数）
OPS = ("put", "put_file", "get", "get_file", "copy", "delete", "delete_prefix", "list", "sign")

#: kind 标签固定枚举（与 storage.STORAGE_KIND_* 一致）
KINDS = ("denied", "missing", "upstream", "error")

_LOCK = threading.Lock()
#: 已注册的 registry 及其收集器：[{"registry", "failures", "duration"}]
_INSTALLS: list[dict] = []


def install(registry: Any) -> bool:
    """把 OBS 观测指标注册进 prometheus_client CollectorRegistry（按 registry 幂等）。

    返回 True 表示本次完成注册；同一 registry 二次调用返回 False（不重复建收集器）。
    注册失败（重名 / prometheus 缺失）只降级为 no-op，不影响存储主流程。
    """
    with _LOCK:
        if any(inst["registry"] is registry for inst in _INSTALLS):
            return False
        try:
            from prometheus_client import Counter, Histogram

            _inst = {
                "registry": registry,
                "failures": Counter(
                    FAILURES_METRIC,
                    "OBS operation failures by op, HTTP status and failure kind.",
                    ["op", "status", "kind"],
                    registry=registry,
                ),
                "duration": Histogram(
                    DURATION_METRIC,
                    "OBS operation duration in seconds by op (its _count is the op request total).",
                    ["op"],
                    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30),
                    registry=registry,
                ),
            }
        except Exception as _e:  # pragma: no cover - prometheus 缺失 / 重复注册
            _log.debug(f"obs_metrics: install skipped: {_e}")
            return False
        _INSTALLS.append(_inst)
        return True


def op_of(op: str) -> str:
    """把任意 op 名归一为固定枚举（未登记 → ``other``）。"""
    raw = str(op or "").strip().lower()
    return raw if raw in OPS else "other"


def kind_of(kind: str) -> str:
    """把任意 kind 归一为固定枚举（未登记 / 空 → ``error``）。"""
    raw = str(kind or "").strip().lower()
    return raw if raw in KINDS else "error"


def status_of(status) -> str:
    """把 HTTP 状态归一为标签值：三位码原样，0/空/异常 → ``"0"``（无 HTTP 响应）。"""
    try:
        st = int(status or 0)
    except (TypeError, ValueError):
        return "other"
    return str(st) if 100 <= st <= 599 else "0"


def observe_failure(op: str, status, kind: str) -> None:
    """记录一次 OBS 操作失败（未安装指标时 no-op）。"""
    labels = (op_of(op), status_of(status), kind_of(kind))
    with _LOCK:
        for inst in _INSTALLS:
            try:
                inst["failures"].labels(op=labels[0], status=labels[1], kind=labels[2]).inc()
            except Exception as _e:  # pragma: no cover - prometheus 版本差异
                _log.debug(f"obs_metrics: failure counter inc failed: {_e}")


def observe_duration(op: str, seconds: float) -> None:
    """记录一次 OBS 操作时延（未安装指标时 no-op；任何异常静默）。"""
    op_name = op_of(op)
    try:
        value = max(0.0, float(seconds or 0.0))
    except (TypeError, ValueError):
        value = 0.0
    with _LOCK:
        for inst in _INSTALLS:
            try:
                inst["duration"].labels(op=op_name).observe(value)
            except Exception as _e:  # pragma: no cover - prometheus 版本差异
                _log.debug(f"obs_metrics: duration observe failed: {_e}")