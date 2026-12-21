"""合入结果一致性（landed_sha）可观测指标（Issue #7171）。

landed_sha 对账是合入路径的关键风险面：发起快照失配、落树与 head 不一致、
提交图无法定论等偏差需要可按状态聚合的比例与趋势，供面板与告警直接消费，
避免偏差长期静默累积。

本模块把对账结果登记为可按状态聚合的计数器：

    grape_landed_sha_status_total{status, decision}        Counter
    grape_landed_sha_source_snapshot_total{outcome}         Counter

分层约束（与 ``src/kernel/handoff_metrics.py`` 同口径）：
- kernel 不 import domains（``scripts/check-arch.py`` R1）；
- ``CollectorRegistry`` 由 insight 域持有，``src/domains/insight/observability/__init__.py``
  启动时 ``install(registry)``；
- worker 包不带 prometheus_client，未安装前 observe 是 no-op，不影响合入主流程；
- 标签取值归一为固定低基数枚举（status / decision / outcome），不塞 sha/仓库名等无界值。
"""
from __future__ import annotations

import logging
import threading
from typing import Any

# 与 src/kernel/landed_sha.py 的枚举对齐（避免 cross-import，保持 kernel 内无环）
_STATUS_VALUES = (
    "matched", "tree_matched", "mismatch", "unknown", "unverified",
)
_DECISION_VALUES = ("passed", "alarmed", "blocked", "unverified", "unknown")
_SOURCE_OUTCOME_VALUES = ("consistent", "mismatch", "unresolved")

STATUS_TOTAL_METRIC = "grape_landed_sha_status_total"
SOURCE_SNAPSHOT_TOTAL_METRIC = "grape_landed_sha_source_snapshot_total"

_log = logging.getLogger("devops-bot")
_LOCK = threading.Lock()
_INSTALLS: list[dict] = []


def install(registry: Any) -> bool:
    """把 landed_sha 指标注册进 prometheus_client CollectorRegistry（按 registry 幂等）。

    返回 True 表示本次完成注册；同一 registry 二次调用返回 False。
    注册失败（重名 / prometheus 缺失）降级为 no-op，不影响合入主流程。
    """
    with _LOCK:
        if any(inst["registry"] is registry for inst in _INSTALLS):
            return False
        try:
            from prometheus_client import Counter

            _inst = {
                "registry": registry,
                "status": Counter(
                    STATUS_TOTAL_METRIC,
                    "Landed-sha reconciliation verdicts by status and gate "
                    "decision (matched/tree_matched/mismatch/unknown/unverified).",
                    ["status", "decision"],
                    registry=registry,
                ),
                "source_snapshot": Counter(
                    SOURCE_SNAPSHOT_TOTAL_METRIC,
                    "Pre-merge source snapshot evaluations by outcome "
                    "(consistent/mismatch/unresolved).",
                    ["outcome"],
                    registry=registry,
                ),
            }
        except Exception as _e:  # pragma: no cover - prometheus 缺失 / 重复注册
            _log.debug(f"landed_sha_metrics: install skipped: {_e}")
            return False
        _INSTALLS.append(_inst)
        return True


def _norm(value, allowed: tuple[str, ...], fallback: str) -> str:
    v = str(value or "").strip().lower()
    return v if v in allowed else fallback


def observe_landed_status(status: str, decision: str) -> None:
    """记录一次落树核对结果（未安装收集器时 no-op，绝不抛）。

    ``status`` 取 landed_sha.py 的 STATUS_* 枚举；
    ``decision`` 取 passed/alarmed/blocked/unverified/unknown。
    """
    s = _norm(status, _STATUS_VALUES, "unknown")
    d = _norm(decision, _DECISION_VALUES, "unknown")
    with _LOCK:
        for inst in _INSTALLS:
            try:
                inst["status"].labels(status=s, decision=d).inc()
            except Exception as _e:  # pragma: no cover - 指标不得影响主流程
                _log.debug(f"landed_sha_metrics: status inc failed: {_e}")


def observe_source_snapshot(mismatch: bool, unresolved: bool) -> None:
    """记录一次发起快照判定结果（未安装收集器时 no-op，绝不抛）。

    ``mismatch=True`` → outcome=mismatch；``unresolved=True`` → outcome=unresolved；
    其余 → consistent。
    """
    if unresolved:
        outcome = "unresolved"
    elif mismatch:
        outcome = "mismatch"
    else:
        outcome = "consistent"
    with _LOCK:
        for inst in _INSTALLS:
            try:
                inst["source_snapshot"].labels(outcome=outcome).inc()
            except Exception as _e:  # pragma: no cover - 指标不得影响主流程
                _log.debug(f"landed_sha_metrics: source_snapshot inc failed: {_e}")
