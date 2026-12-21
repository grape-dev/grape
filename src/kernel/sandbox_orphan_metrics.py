"""Issue #4809：沙箱孤儿 / 任务状态错位 / 槽位泄漏 / 对账段级失败计数指标。

与 ``src/kernel/sandbox_status_metrics.py`` 同口径的可安装收集器：
- kernel 不 import domains（check-arch R1）；
- ``CollectorRegistry`` 由 insight 域持有，这里只定义收集器，由
  ``src/domains/insight/observability/__init__.py`` 启动注册；
- 未安装时 record 为 no-op，不影响对账主流程。
"""
from __future__ import annotations

import threading
from typing import Any

from src.kernel.config import log

ORPHAN_SANDBOX_RUNNING_METRIC = "grape_orphan_sandbox_running_total"
TASK_STATE_DESYNC_METRIC = "grape_task_state_desync_total"
SANDBOX_SLOT_LEAKED_METRIC = "grape_sandbox_slot_leaked_total"
# 对账自身失效的可见信号：三个动作计数只统计成功回收，段级失败必须单独计数，
# 否则「sweeper 连续失效」与「本轮无孤儿」在指标上同形（CS3-02）。
ORPHAN_SWEEP_FAILURE_METRIC = "grape_orphan_sweep_failure_total"

# 各计数器的标签名：动作计数按原因聚合，失败计数按失败段聚合。
_LABEL_NAMES = {
    "orphan": "reason",
    "desync": "reason",
    "leaked": "reason",
    "failed": "segment",
}

_LOCK = threading.Lock()
_INSTALLS: list[dict] = []


def install(registry: Any) -> bool:
    """把孤儿/泄漏/段级失败计数器注册进 CollectorRegistry（按 registry 幂等）。"""
    with _LOCK:
        if any(inst["registry"] is registry for inst in _INSTALLS):
            return False
        try:
            from prometheus_client import Counter

            _inst = {
                "registry": registry,
                "orphan": Counter(
                    ORPHAN_SANDBOX_RUNNING_METRIC,
                    "Sandbox ledger rows still open while their task is terminal/missing "
                    "and last activity exceeded the threshold.",
                    ["reason"], registry=registry),
                "desync": Counter(
                    TASK_STATE_DESYNC_METRIC,
                    "Tasks whose sandbox reached a terminal state (or worker reported) "
                    "but task state stayed non-terminal.",
                    ["reason"], registry=registry),
                "leaked": Counter(
                    SANDBOX_SLOT_LEAKED_METRIC,
                    "Provider sandbox slots still held after an orphan reclaim attempt.",
                    ["reason"], registry=registry),
                "failed": Counter(
                    ORPHAN_SWEEP_FAILURE_METRIC,
                    "Reconcile sweeper segments that failed this round; a segment failure "
                    "makes an empty round indistinguishable from a healthy one.",
                    ["segment"], registry=registry),
            }
        except ValueError:  # pragma: no cover - 同一 registry 重复注册
            return False
        _INSTALLS.append(_inst)
        return True


def _norm(label) -> str:
    return str(label or "unknown").strip().lower()[:64] or "unknown"


def _inc(key: str, label: str) -> None:
    with _LOCK:
        for inst in _INSTALLS:
            try:
                inst[key].labels(**{_LABEL_NAMES[key]: _norm(label)}).inc()
            except Exception as _e:  # pragma: no cover - 指标不得影响主流程
                log.debug(f"sandbox_orphan_metrics.{key} skipped: {_e}")


def record_orphan_sandbox_running(reason="") -> None:
    """记录一次「沙箱台账 open 但任务终态/缺失且超阈值」孤儿。"""
    _inc("orphan", reason)


def record_task_state_desync(reason="") -> None:
    """记录一次「沙箱已终态但任务仍非终态」状态错位收敛。"""
    _inc("desync", reason)


def record_sandbox_slot_leaked(reason="") -> None:
    """记录一次回收后仍泄漏的 provider 槽位（杀箱失败等）。"""
    _inc("leaked", reason)


def record_sweep_failure(segment="") -> None:
    """记录一次对账段级失败（``sandbox_read`` / ``task_read`` / ``recheck`` / ``write``）。"""
    _inc("failed", segment)
