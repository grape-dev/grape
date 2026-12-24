from __future__ import annotations

import logging
from typing import Any

log = logging.getLogger(__name__)


_DECISIONS_ANCHOR = "_grape_authz_decisions_total"
_DURATION_ANCHOR = "_grape_authz_decision_duration_seconds"
_LOG_WRITES_ANCHOR = "_grape_authz_decision_log_writes_total"

_DECISIONS_TOTAL: Any = None
_DECISION_DURATION: Any = None
_DECISION_LOG_WRITES: Any = None


def _install_metrics() -> None:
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
    except Exception as exc:
        log.warning("authz observability metrics unavailable: %s", exc)


def install() -> None:
    _install_metrics()


def observe_decision(allow: bool, reason: str, duration_s: float) -> None:
    _install_metrics()
    if _DECISIONS_TOTAL is None:
        return
    try:
        label = "true" if allow else "false"
        _DECISIONS_TOTAL.labels(allow=label, reason=str(reason or "UNKNOWN")).inc()
        _DECISION_DURATION.labels(allow=label).observe(max(0.0, float(duration_s)))
    except Exception:
        return


def observe_decision_log_write(ok: bool) -> None:
    _install_metrics()
    if _DECISION_LOG_WRITES is None:
        return
    try:
        _DECISION_LOG_WRITES.labels(result="ok" if ok else "error").inc()
    except Exception:
        return
