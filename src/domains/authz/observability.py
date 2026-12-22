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

# <undecided: 需 decide 延迟分布实测后定桶>；当前按毫秒到秒的对数尺度覆盖 PDP 调用耗时。
_DECISION_DURATION_BUCKETS = (
    0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5,
)

_DECISIONS_ANCHOR = "_grape_authz_decisions_total"
_DURATION_ANCHOR = "_grape_authz_decision_duration_seconds"
_LOG_WRITES_ANCHOR = "_grape_authz_decision_log_writes_total"

_DECISIONS_TOTAL: Any = None
_DECISION_DURATION: Any = None
_DECISION_LOG_WRITES: Any = None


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
                buckets=_DECISION_DURATION_BUCKETS,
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