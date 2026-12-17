"""组织下派/供给指标（可安装收集器，A13 整改）。

分层约束：kernel 不能 import domains（check-arch R1 HARD）；Prometheus 的
CollectorRegistry 由 insight 域持有。这里只定义「可安装的收集器 + 无副作用的
observe 入口」，由 insight 的 metrics server 启动时调用 ``install(registry)`` 注入。
安装前 observe() 是 no-op。口径与 ``src/kernel/gsb/metrics.py`` 一致。
"""
from __future__ import annotations

from typing import Any

_DISPATCH_TOTAL: Any = None
_DB_RECONNECTS: Any = None
_DB_WAL_VALID: Any = None
_DISPATCH_DURATION: Any = None
_PROVISION_TOTAL: Any = None
_PROVISION_DURATION: Any = None
_INFLIGHT: Any = None
_PIPELINE_ITEMS: Any = None
_PIPELINE_RUNS: Any = None
_OUTBOX_TOTAL: Any = None
_OUTBOX_ATTEMPTS: Any = None
_OUTBOX_BACKLOG: Any = None
_SRE_SKIP_TOTAL: Any = None
_AUTHZ_SHADOW_TOTAL: Any = None

_BUCKETS = (0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 300, 600)


def install(registry: Any) -> None:
    """把组织下派/供给指标注册到 prometheus_client CollectorRegistry（幂等）。"""
    global _DISPATCH_TOTAL, _DISPATCH_DURATION, _PROVISION_TOTAL
    global _PROVISION_DURATION, _INFLIGHT, _PIPELINE_ITEMS, _PIPELINE_RUNS
    global _DB_RECONNECTS, _DB_WAL_VALID
    global _OUTBOX_TOTAL, _OUTBOX_ATTEMPTS, _OUTBOX_BACKLOG, _SRE_SKIP_TOTAL
    global _AUTHZ_SHADOW_TOTAL
    if _DISPATCH_TOTAL is not None:
        return
    from prometheus_client import Counter, Gauge, Histogram

    try:
        _DISPATCH_TOTAL = Counter(
            "grape_org_dispatch_total",
            "Organization dispatch events.",
            ["action", "status"],
            registry=registry,
        )
        _DISPATCH_DURATION = Histogram(
            "grape_org_dispatch_duration_seconds",
            "Organization dispatch action duration.",
            ["action"],
            registry=registry,
            buckets=_BUCKETS,
        )
        _PROVISION_TOTAL = Counter(
            "grape_org_provision_total",
            "Organization provisioning attempts.",
            ["result"],
            registry=registry,
        )
        _PROVISION_DURATION = Histogram(
            "grape_org_provision_duration_seconds",
            "Organization provisioning duration.",
            ["result"],
            registry=registry,
            buckets=_BUCKETS,
        )
        _INFLIGHT = Gauge(
            "grape_org_dispatch_inflight",
            "Organization dispatches currently not in a terminal state.",
            registry=registry,
        )
        _PIPELINE_ITEMS = Counter(
            "grape_pipeline_advance_items_total",
            "Pipeline advance items by result.",
            ["result"],
            registry=registry,
        )
        _PIPELINE_RUNS = Counter(
            "grape_pipeline_advance_runs_total",
            "Pipeline advance rounds by outcome.",
            ["result"],
            registry=registry,
        )
        # A13：组织下派终态评论 outbox 与 SRE 跳过链路必须可观测。
        _OUTBOX_TOTAL = Counter(
            "grape_org_dispatch_comment_outbox_total",
            "Organization dispatch terminal comment outbox outcomes.",
            ["result"],
            registry=registry,
        )
        _OUTBOX_ATTEMPTS = Histogram(
            "grape_org_dispatch_comment_outbox_attempts",
            "Attempts consumed by terminal comment outbox deliveries.",
            ["result"],
            registry=registry,
            buckets=(1, 2, 3, 4, 5, 6, 8, 10, 20),
        )
        _OUTBOX_BACKLOG = Gauge(
            "grape_org_dispatch_comment_outbox_backlog",
            "Terminal comment outbox rows pending/failed/sending.",
            registry=registry,
        )
        _SRE_SKIP_TOTAL = Counter(
            "grape_org_dispatch_sre_skip_total",
            "Terminal SRE skip decisions by stage/result.",
            ["stage", "result"],
            registry=registry,
        )
        _AUTHZ_SHADOW_TOTAL = Counter(
            "grape_org_dispatch_authz_shadow_total",
            "Dispatch authz shadow samples by endpoint and legacy/decision outcome.",
            ["endpoint", "legacy", "decision"],
            registry=registry,
        )
    except ValueError:  # pragma: no cover - 同一 registry 重复注册
        pass
    try:
        # Issue #3588：SQLite 自愈连接指标（失效检测/恢复可告警，A13 接入）
        _DB_RECONNECTS = Counter(
            "grape_db_reconnects_total",
            "SQLite self-healing connection rebuilds.",
            ["db"],
            registry=registry,
        )
        _DB_WAL_VALID = Gauge(
            "grape_db_wal_valid",
            "WAL/SHM validity per self-healed connection (1 valid, 0 stale).",
            ["db"],
            registry=registry,
        )
    except ValueError:  # pragma: no cover - 同一 registry 重复注册
        pass


def observe_dispatch(action: str, status: str = "", seconds: float | None = None) -> None:
    """记录一次下派动作（created/reused/terminal/cancelled/retried）。"""
    if _DISPATCH_TOTAL is None:
        return
    _DISPATCH_TOTAL.labels(action=str(action), status=str(status or "")).inc()
    if seconds is not None and _DISPATCH_DURATION is not None:
        _DISPATCH_DURATION.labels(action=str(action)).observe(float(seconds))


def observe_provision(result: str, seconds: float | None = None) -> None:
    """记录一次组织供给结果（ready/failed/skipped/lease_lost）。"""
    if _PROVISION_TOTAL is None:
        return
    _PROVISION_TOTAL.labels(result=str(result or "unknown")).inc()
    if seconds is not None and _PROVISION_DURATION is not None:
        _PROVISION_DURATION.labels(result=str(result or "unknown")).observe(float(seconds))


def set_dispatch_inflight(count: int) -> None:
    """设置当前非终态下派批次数。"""
    if _INFLIGHT is None:
        return
    _INFLIGHT.set(max(0, int(count or 0)))


def observe_pipeline_advance(stats: dict | None = None) -> None:
    """记录一轮流水线确定性推进（advanced/scanned/skipped/errored 与轮次结果）。"""
    if _PIPELINE_ITEMS is None or _PIPELINE_RUNS is None:
        return
    stats = stats or {}

    def _num(key: str) -> int:
        try:
            return int(stats.get(key) or 0)
        except (TypeError, ValueError):
            return 0

    # Issue #4328（PR #2149 复审 Optional）：errored 与被隔离的异常同口径进指标，
    # 否则按任务隔离的失败只存在于日志面，告警无法量化。
    for key in ("advanced", "scanned", "skipped", "errored"):
        value = _num(key)
        if value:
            _PIPELINE_ITEMS.labels(result=key).inc(value)
    if stats.get("busy"):
        result = "busy"
    elif _num("advanced") > 0:
        result = "advanced"
    elif _num("errored") > 0:
        result = "errored"
    elif _num("scanned") > 0:
        result = "idle"
    else:
        result = "empty"
    _PIPELINE_RUNS.labels(result=result).inc()


def observe_comment_outbox(result: str, attempts: int = 0) -> None:
    """记录一次 outbox 投递结果（sent/failed/dead/invalid）。"""
    if _OUTBOX_TOTAL is None:
        return
    label = str(result or "unknown")
    _OUTBOX_TOTAL.labels(result=label).inc()
    if _OUTBOX_ATTEMPTS is not None:
        try:
            _OUTBOX_ATTEMPTS.labels(result=label).observe(max(0, int(attempts or 0)))
        except (TypeError, ValueError):
            pass


def set_comment_outbox_backlog(count: int) -> None:
    """刷新 outbox 积压 gauge（pending/failed/sending）。"""
    if _OUTBOX_BACKLOG is None:
        return
    _OUTBOX_BACKLOG.set(max(0, int(count or 0)))


def observe_sre_skip(stage: str, result: str = "skipped") -> None:
    """记录一次组织下派末尾 SRE 跳过决策（precheck/dispatch/finalize）。"""
    if _SRE_SKIP_TOTAL is None:
        return
    _SRE_SKIP_TOTAL.labels(stage=str(stage or "unknown"),
                           result=str(result or "unknown")).inc()


def observe_authz_shadow(endpoint: str, legacy: str, decision: str) -> None:
    """记录一次下派鉴权的 shadow 对拍样本（Issue #3832）。

    每样本一行，标签为旧行为决策与新语义决策；分歧计数由查询侧对两列标签求差
    得到（``legacy != decision``），不在指标里重复存一份派生值。
    """
    if _AUTHZ_SHADOW_TOTAL is None:
        return
    _AUTHZ_SHADOW_TOTAL.labels(
        endpoint=str(endpoint or "unknown"),
        legacy=str(legacy or "unknown"),
        decision=str(decision or "unknown"),
    ).inc()


def observe_db_reconnect(db_label: str) -> None:
    """记录一次自愈重建（Issue #3588，A13）。"""
    if _DB_RECONNECTS is None:
        return
    _DB_RECONNECTS.labels(db=str(db_label or "unknown")).inc()


def set_db_wal_valid(db_label: str, valid: bool) -> None:
    """刷新 WAL/SHM 有效性（Issue #3588，A13；stale=0，valid=1）。"""
    if _DB_WAL_VALID is None:
        return
    _DB_WAL_VALID.labels(db=str(db_label or "unknown")).set(1 if valid else 0)
