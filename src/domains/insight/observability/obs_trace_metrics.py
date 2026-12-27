from __future__ import annotations

try:
    from prometheus_client import Counter, Histogram
except Exception:
    from src.domains.insight.observability import Counter, Histogram

LOCK_HOLD_METRIC = "grape_obs_trace_lock_hold_seconds"
STAMP_ROWS_METRIC = "grape_obs_trace_stamp_rows_total"

LOCK_OPS = ("timeline", "stamp_batch", "manual_stamp")
STAMP_TRIGGERS = ("startup", "background", "manual")
STAMP_OUTCOMES = ("ok", "failed")

_LOCK_BUCKETS = (0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30)

_lock_hist = None
_stamp_counter = None


def install(registry) -> None:
    global _lock_hist, _stamp_counter
    if _lock_hist is not None:
        return
    _lock_hist = Histogram(
        LOCK_HOLD_METRIC,
        "Hold duration of trace-related DB lock sections in seconds, by op.",
        ["op"],
        buckets=_LOCK_BUCKETS,
        registry=registry,
    )
    _stamp_counter = Counter(
        STAMP_ROWS_METRIC,
        "Task rows stamped with trace ids, by trigger and outcome.",
        ["trigger", "outcome"],
        registry=registry,
    )


def observe_lock_hold(op: str, seconds: float) -> None:
    if _lock_hist is None:
        return
    try:
        label = (op or "").strip().lower()
        if label not in LOCK_OPS:
            label = "other"
        _lock_hist.labels(op=label).observe(max(0.0, float(seconds)))
    except Exception:
        return


def record_stamp_rows(trigger: str, outcome: str, rows: int = 0) -> None:
    if _stamp_counter is None:
        return
    try:
        trig = (trigger or "").strip().lower()
        if trig not in STAMP_TRIGGERS:
            trig = "background"
        out = (outcome or "").strip().lower()
        if out not in STAMP_OUTCOMES:
            out = "failed"
        try:
            n = max(0, int(rows or 0))
        except (TypeError, ValueError):
            n = 0
        _stamp_counter.labels(trigger=trig, outcome=out).inc(n if out == "ok" else 1)
    except Exception:
        return
