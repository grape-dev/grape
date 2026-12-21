"""级联终态收敛指标（Issue #3877）：缺列降级 / 收敛失败的计数器。

背景
----
分库（三库）拓扑下存量 runtime 库的 ``events`` 表缺 ``cascade_*`` 五列，
``_cascade_event_terminal_impl`` 的终态 UPDATE 每次抛 ``1054 Unknown column``：
事件终态收敛 100% 失败、``event_active_guard`` 不释放（只能等 TTL 30min），
而失败被外层 ``except`` 吞成一条 WARNING —— 72 小时 54 次，值守无从感知。

本模块把「收敛失败 / 缺列降级」升级为可按 reason/stage 聚合的计数指标；
日志侧由 ``service`` 打结构化行（Loki 可检索），两条通道互不依赖。

分层约束（与 ``src/kernel/comment_metrics.py`` 同口径）
----------------------------------------------------
- kernel 不 import domains（``scripts/check-arch.py`` R1）；
- ``CollectorRegistry`` 由 insight 域持有，这里只定义「可安装收集器」，
  由 ``src/domains/insight/observability/__init__.py`` 启动时 ``install(registry)``；
  未安装时所有 observe 是 no-op（worker 进程不暴露 /metrics，也不影响主流程）；
- 标签取值限枚举，控制基数：``reason``/``stage`` 固定枚举；``missing`` 是
  ``events`` 五列的子集拼串（最多 32 种组合）。
"""
from __future__ import annotations

import threading
from typing import Any, Iterable

FAIL_METRIC = "grape_event_cascade_converge_failed_total"
DEGRADED_METRIC = "grape_event_cascade_converge_degraded_total"
#: Issue #4350 复审：写入点收到「无 ?→%s 方言层」的裸 pymysql 游标次数。
#: 进程内告警按游标类型只打一次，跨副本/跨重启的调用方漂移只能靠本计数聚合观测。
RAW_CURSOR_METRIC = "grape_event_cascade_raw_cursor_total"
#: Issue #6669 发布校验：窗口内命中「无原始错误」的合成补偿终态存量。
#: 用 Gauge 而非 Counter：巡检每轮重复扫描同一 24h 窗口，Counter 只增不减无法
#: 表征「修复生效后回落」；存量覆盖写归零即修复生效，持续 >0 说明仍漏路径或未部署。
SOURCELESS_METRIC = "grape_event_cascade_sourceless_compensation"
#: 每次成功落库的终态收敛按结论分桶计数。回报成功率 = 非补偿分桶 / 总量，
#: 补偿行占比 = compensated / 总量，观测面板据此查询，无需再 grep 事件 result。
REPORT_METRIC = "grape_event_terminal_report_total"

#: 收敛失败原因（枚举）：未知列 / 无可写列 / 锁等待(1205/1213) / 其它 DB 错误 / 未知
FAIL_REASONS = ("unknown_column", "no_writable_columns", "lock_conflict",
                "db_error", "unknown")
#: 失败阶段（枚举）：prepare（算终态/取真实结论）/ update（终态 UPDATE）/ guard（守卫释放）/
#: cascade_failure_phase（重试耗尽后的 failure_phase 归因写入）
FAIL_STAGES = ("prepare", "update", "guard", "cascade_failure_phase")
#: 终态回报结论分桶：真实结论回填 / 无源合成补偿 / 带归因的合成补偿
REPORT_OUTCOMES = ("backfilled", "compensated", "compensated_attributed")
#: 裸游标类型标签（枚举）：pymysql 游标类名未知的一律归 other，控制基数
RAW_CURSOR_TYPES = ("Cursor", "DictCursor", "SSCursor", "SSDictCursor", "other")

_LOCK = threading.Lock()
#: 已注册的 registry 及其收集器：[{"registry", "failed", "degraded", "raw_cursor",
#: "sourceless", "report"}]
_INSTALLS: list[dict] = []


def install(registry: Any) -> bool:
    """把收敛指标注册进 prometheus_client CollectorRegistry（按 registry 幂等）。

    返回 True 表示本次完成注册；同一 registry 二次调用返回 False（不重复建收集器）。
    注册失败（重名等）只降级为 no-op，不影响收敛主流程。
    """
    with _LOCK:
        if any(inst["registry"] is registry for inst in _INSTALLS):
            return False
        try:
            from prometheus_client import Counter, Gauge

            _inst = {
                "registry": registry,
                "failed": Counter(
                    FAIL_METRIC,
                    "Event cascade terminal convergence failures by enum reason/stage.",
                    ["reason", "stage"],
                    registry=registry,
                ),
                "degraded": Counter(
                    DEGRADED_METRIC,
                    "Event cascade terminal convergence degraded to writing existing "
                    "columns only (missing cascade_* columns).",
                    ["missing"],
                    registry=registry,
                ),
                "raw_cursor": Counter(
                    RAW_CURSOR_METRIC,
                    "Event cascade terminal write point received a raw pymysql cursor "
                    "without the ?->%s dialect layer (Issue #4350).",
                    ["cursor_type"],
                    registry=registry,
                ),
                "sourceless": Gauge(
                    SOURCELESS_METRIC,
                    "Synthetic cascade compensation terminals without original error "
                    "evidence currently in the release-check window (Issue #6669).",
                    registry=registry,
                ),
                "report": Counter(
                    REPORT_METRIC,
                    "Event terminal reports by outcome (backfilled/compensated).",
                    ["outcome"],
                    registry=registry,
                ),
            }
        except ValueError:  # pragma: no cover - 同一 registry 重复注册
            return False
        _INSTALLS.append(_inst)
        return True


def classify_failure(detail) -> str:
    """把收敛异常归到枚举 reason（未知一律 unknown，不丢数、不涨基数）。"""
    text = "" if detail is None else str(detail)
    low = text.lower()
    if "no writable column" in low:
        return "no_writable_columns"
    if "1054" in low or "unknown column" in low or "no such column" in low:
        return "unknown_column"
    if "1205" in low or "1213" in low or "lock wait timeout" in low or "deadlock" in low:
        return "lock_conflict"
    if text:
        return "db_error"
    return "unknown"


def _norm_reason(reason) -> str:
    r = (reason or "").strip().lower()
    return r if r in FAIL_REASONS else "unknown"


def _norm_stage(stage) -> str:
    s = (stage or "").strip().lower()
    return s if s in FAIL_STAGES else "update"


def cursor_type_label(cursor_type) -> str:
    """裸游标类型标签值：只放行枚举内的 pymysql 游标类名，其余归 ``other``。"""
    t = str(cursor_type or "").strip()
    return t if t in RAW_CURSOR_TYPES else "other"


#: 缺列标签最大长度（PR #2157 复审 C3 数值证据门）：Prometheus label 值越长基数越大，
#: cascade 五列全缺时拼接约 90 字符，96 覆盖实际取值且留一点余量后即截断保基数可控。
MISSING_LABEL_MAX_CHARS = 96


def missing_label(columns: Iterable[str] | None) -> str:
    """缺列标签值：列名按固定顺序拼串（空 → ``-``，超长截断防标签爆炸）。"""
    _cols = sorted({str(c).strip() for c in (columns or ()) if str(c).strip()})
    if not _cols:
        return "-"
    return ",".join(_cols)[:MISSING_LABEL_MAX_CHARS]


def observe_failed(reason, stage: str = "update") -> dict:
    """记录一次收敛失败，返回归一后的 ``{"reason", "stage"}``（调用方据此打日志）。"""
    r = _norm_reason(reason)
    s = _norm_stage(stage)
    with _LOCK:
        for inst in _INSTALLS:
            try:
                inst["failed"].labels(reason=r, stage=s).inc()
            except Exception:  # pragma: no cover - prometheus 版本差异
                pass
    return {"reason": r, "stage": s}


def observe_degraded(missing_columns: Iterable[str] | None) -> str:
    """记录一次「缺列降级」（只写存在列），返回归一后的 missing 标签值。"""
    label = missing_label(missing_columns)
    with _LOCK:
        for inst in _INSTALLS:
            try:
                inst["degraded"].labels(missing=label).inc()
            except Exception:  # pragma: no cover - prometheus 版本差异
                pass
    return label


def observe_raw_cursor(cursor_type) -> str:
    """记录一次「写入点收到裸 pymysql 游标」（Issue #4350 复审），返回标签值。"""
    label = cursor_type_label(cursor_type)
    with _LOCK:
        for inst in _INSTALLS:
            try:
                inst["raw_cursor"].labels(cursor_type=label).inc()
            except Exception:  # pragma: no cover - prometheus 版本差异
                # 本函数是 PR 新增观测点，按 #4262 ratchet 不新增静默吞异常：
                # inc 失败即交还标签值（调用方日志照常输出），旁路不阻断主流程。
                return label
    return label


def set_sourceless(count: int = 0) -> int:
    """把发布校验窗口内的无源补偿存量写入 Gauge（Issue #6669）。

    覆盖写当前存量：同一批 seq 反复命中不累加，修复生效后归零。返回写入值。
    """
    try:
        _n = max(0, int(count))
    except (TypeError, ValueError):
        _n = 0
    with _LOCK:
        for inst in _INSTALLS:
            try:
                inst["sourceless"].set(_n)
            except Exception:  # pragma: no cover - prometheus 版本差异
                pass
    return _n


def observe_report(*, backfilled: bool = False, attributed: bool = False) -> str:
    """记录一次成功落库的终态回报，返回 outcome 标签。

    真实结论回填 → ``backfilled``；合成补偿按是否带归因分 ``compensated`` /
    ``compensated_attributed``。面板用非补偿分桶 / 全部 = 终态回报成功率，
    ``compensated*`` / 全部 = 补偿行占比。
    """
    if backfilled:
        label = "backfilled"
    elif attributed:
        label = "compensated_attributed"
    else:
        label = "compensated"
    with _LOCK:
        for inst in _INSTALLS:
            try:
                inst["report"].labels(outcome=label).inc()
            except Exception:  # pragma: no cover - prometheus 版本差异
                pass
    return label


def reset() -> None:
    """清空计数（测试用；不影响已安装的收集器对象本体）。"""
    with _LOCK:
        _INSTALLS.clear()