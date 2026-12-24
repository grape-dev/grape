"""authz 域可观测接入（A13）：Metrics + Tempo span + Pyroscope feature 标签。

判定结果此前只落 `grape_t_auth_decision_log` 原始表，Prometheus/Tempo/Pyroscope
三个面都看不到 allow/deny 与 reason 维度；此模块把 decide/log_decision 的判定
结果与耗时统一埋点。未安装 prometheus_client 或未启用 OTel/Pyroscope 时均降级为
no-op，不阻断业务判定。
"""
from __future__ import annotations

import logging
from typing import Any

log = logging.getLogger(__name__)

# 不再自定延迟分桶；使用 prometheus_client 默认桶，待 decide 延迟分布实测后
# 再评估是否需要自定义桶。

_DECISIONS_ANCHOR = "_grape_authz_decisions_total"
_DURATION_ANCHOR = "_grape_authz_decision_duration_seconds"
_LOG_WRITES_ANCHOR = "_grape_authz_decision_log_writes_total"

_DECISIONS_TOTAL: Any = None
_DECISION_DURATION: Any = None
_DECISION_LOG_WRITES: Any = None
_VCS_SYNC_GAUGES: dict[str, Any] = {}
_VCS_SYNC_ANCHORS = {
    "coverage": "_grape_authz_vcs_sync_coverage",
    "pending": "_grape_authz_vcs_sync_pending",
    "unknown_ratio": "_grape_authz_vcs_sync_unknown_ratio",
    "last_run_timestamp": "_grape_authz_vcs_sync_last_run_timestamp",
    "ok": "_grape_authz_vcs_sync_ok",
}


def _install_metrics() -> None:
    """惰性注册到 insight 导出 registry；重复注册/缺依赖都静默降级为 no-op。"""
    global _DECISIONS_TOTAL, _DECISION_DURATION, _DECISION_LOG_WRITES
    if _DECISIONS_TOTAL is not None:
        return
    try:
        from prometheus_client import Counter, Histogram

        from src.domains.insight.observability import registry as _reg

        decisions = getattr(_reg, _DECISIONS_ANCHOR, None)
        if decisions is None:
            decisions = Counter(
                "grape_authz_decisions_total",
                "authz PDP decisions by allow flag and reason code",
                ("allow", "reason"),
                registry=_reg,
            )
            setattr(_reg, _DECISIONS_ANCHOR, decisions)
        duration = getattr(_reg, _DURATION_ANCHOR, None)
        if duration is None:
            duration = Histogram(
                "grape_authz_decision_duration_seconds",
                "authz PDP decide latency in seconds",
                ("allow",),
                registry=_reg,
            )
            setattr(_reg, _DURATION_ANCHOR, duration)
        log_writes = getattr(_reg, _LOG_WRITES_ANCHOR, None)
        if log_writes is None:
            log_writes = Counter(
                "grape_authz_decision_log_writes_total",
                "authz decision log inserts by result (ok|error)",
                ("result",),
                registry=_reg,
            )
            setattr(_reg, _LOG_WRITES_ANCHOR, log_writes)
        _DECISIONS_TOTAL = decisions
        _DECISION_DURATION = duration
        _DECISION_LOG_WRITES = log_writes
    except Exception as exc:  # noqa: BLE001 - 观测降级不影响判定
        log.warning("authz observability metrics unavailable: %s", exc)


def install() -> None:
    """启动期预注册 authz 指标（tracing/profiling 由进程级配置启用，此处幂等）。"""
    _install_metrics()


def observe_decision(allow: bool, reason: str, duration_s: float) -> None:
    """记录一次 decide 的结论与耗时；指标失败不改变判定结果。"""
    _install_metrics()
    if _DECISIONS_TOTAL is None:
        return
    try:
        label = "true" if allow else "false"
        _DECISIONS_TOTAL.labels(allow=label, reason=str(reason or "UNKNOWN")).inc()
        _DECISION_DURATION.labels(allow=label).observe(max(0.0, float(duration_s)))
    except Exception:  # noqa: BLE001 - 观测降级
        return


def observe_decision_log_write(ok: bool) -> None:
    """记录判定流水落库结果；写入失败仍需由调用方抛出。"""
    _install_metrics()
    if _DECISION_LOG_WRITES is None:
        return
    try:
        _DECISION_LOG_WRITES.labels(result="ok" if ok else "error").inc()
    except Exception:  # noqa: BLE001 - 观测降级
        return


def _install_vcs_sync_metrics() -> None:
    if _VCS_SYNC_GAUGES:
        return
    try:
        from prometheus_client import Gauge

        from src.domains.insight.observability import registry as _reg

        specs = {
            "coverage": ("grape_authz_vcs_sync_coverage", "repo-level vcs role sync coverage"),
            "pending": ("grape_authz_vcs_sync_pending", "pending vcs role sync candidates"),
            "unknown_ratio": ("grape_authz_vcs_sync_unknown_ratio", "unknown vcs role ratio"),
            "last_run_timestamp": ("grape_authz_vcs_sync_last_run_timestamp", "last reconcile timestamp"),
            "ok": ("grape_authz_vcs_sync_ok", "enforce gate readiness (1 ok, 0 blocked)"),
        }
        for key, (name, desc) in specs.items():
            anchor = _VCS_SYNC_ANCHORS[key]
            gauge = getattr(_reg, anchor, None)
            if gauge is None:
                gauge = Gauge(name, desc, registry=_reg)
                setattr(_reg, anchor, gauge)
            _VCS_SYNC_GAUGES[key] = gauge
    except Exception as exc:  # noqa: BLE001 - 观测降级不影响业务
        log.warning("authz vcs sync metrics unavailable: %s", exc)


def observe_vcs_sync(status: dict) -> None:
    _install_vcs_sync_metrics()
    if not _VCS_SYNC_GAUGES:
        return
    try:
        _VCS_SYNC_GAUGES["coverage"].set(float(status.get("coverage") or 0.0))
        _VCS_SYNC_GAUGES["pending"].set(float(status.get("pending") or 0))
        _VCS_SYNC_GAUGES["unknown_ratio"].set(float(status.get("unknown_ratio") or 0.0))
        _VCS_SYNC_GAUGES["ok"].set(1.0 if status.get("ok") else 0.0)
        from datetime import datetime, timezone
        raw = str(status.get("last_run_at") or "")
        if raw:
            ts = datetime.strptime(raw, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
            _VCS_SYNC_GAUGES["last_run_timestamp"].set(ts)
    except Exception as exc:  # noqa: BLE001 - 观测降级
        log.debug("authz vcs sync metrics update skipped: %s", exc)
        return