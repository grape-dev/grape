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
    except ValueError:
        pass
    try:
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
    except ValueError:
        pass


def observe_dispatch(action: str, status: str = "", seconds: float | None = None) -> None:
    if _DISPATCH_TOTAL is None:
        return
    _DISPATCH_TOTAL.labels(action=str(action), status=str(status or "")).inc()
    if seconds is not None and _DISPATCH_DURATION is not None:
        _DISPATCH_DURATION.labels(action=str(action)).observe(float(seconds))


def observe_provision(result: str, seconds: float | None = None) -> None:
    if _PROVISION_TOTAL is None:
        return
    _PROVISION_TOTAL.labels(result=str(result or "unknown")).inc()
    if seconds is not None and _PROVISION_DURATION is not None:
        _PROVISION_DURATION.labels(result=str(result or "unknown")).observe(float(seconds))


def set_dispatch_inflight(count: int) -> None:
    if _INFLIGHT is None:
        return
    _INFLIGHT.set(max(0, int(count or 0)))


def observe_pipeline_advance(stats: dict | None = None) -> None:
    if _PIPELINE_ITEMS is None or _PIPELINE_RUNS is None:
        return
    stats = stats or {}

    def _num(key: str) -> int:
        try:
            return int(stats.get(key) or 0)
        except (TypeError, ValueError):
            return 0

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
    if _OUTBOX_BACKLOG is None:
        return
    _OUTBOX_BACKLOG.set(max(0, int(count or 0)))


def observe_sre_skip(stage: str, result: str = "skipped") -> None:
    if _SRE_SKIP_TOTAL is None:
        return
    _SRE_SKIP_TOTAL.labels(stage=str(stage or "unknown"),
                           result=str(result or "unknown")).inc()


def observe_authz_shadow(endpoint: str, legacy: str, decision: str) -> None:
    if _AUTHZ_SHADOW_TOTAL is None:
        return
    _AUTHZ_SHADOW_TOTAL.labels(
        endpoint=str(endpoint or "unknown"),
        legacy=str(legacy or "unknown"),
        decision=str(decision or "unknown"),
    ).inc()


def observe_db_reconnect(db_label: str) -> None:
    if _DB_RECONNECTS is None:
        return
    _DB_RECONNECTS.labels(db=str(db_label or "unknown")).inc()


def set_db_wal_valid(db_label: str, valid: bool) -> None:
    if _DB_WAL_VALID is None:
        return
    _DB_WAL_VALID.labels(db=str(db_label or "unknown")).set(1 if valid else 0)
