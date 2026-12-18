"""追踪回填的锁耗时与回填行数指标。

``timeline()`` 曾同步回填 trace id，请求线程持有全局 db_lock 去扫表与整批写回；
把回填移到后台后，这里暴露两件事：
- ``grape_obs_trace_lock_hold_seconds{op}``：trace 相关锁段持锁时长，op 为
  timeline / stamp_batch / manual_stamp；看门狗上限是 5s，告警阈值 2.5s；
- ``grape_obs_trace_stamp_rows_total{trigger,outcome}``：每次回填尝试的行数与成败，
  trigger 为 startup / background / manual。

worker 包没有 prometheus_client 时退化为 no-op 桩（从 observability 取用），
未 install 前记录函数同样是 no-op。
"""
from __future__ import annotations

try:
    from prometheus_client import Counter, Histogram
except Exception:  # pragma: no cover - worker 包路径
    from src.domains.insight.observability import Counter, Histogram  # noqa: F401

LOCK_HOLD_METRIC = "grape_obs_trace_lock_hold_seconds"
STAMP_ROWS_METRIC = "grape_obs_trace_stamp_rows_total"

LOCK_OPS = ("timeline", "stamp_batch", "manual_stamp")
STAMP_TRIGGERS = ("startup", "background", "manual")
STAMP_OUTCOMES = ("ok", "failed")

# 桶覆盖 2.5s 告警线、5s 看门狗上限与 10s 超限档
_LOCK_BUCKETS = (0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30)

_lock_hist = None
_stamp_counter = None


def install(registry) -> None:
    """把两个指标注册进指定 registry（observability.__init__ 调用，幂等）。"""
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
        "Rows stamped into agent_tasks trace ids, by trigger and outcome.",
        ["trigger", "outcome"],
        registry=registry,
    )


def observe_lock_hold(op: str, seconds: float) -> None:
    """记录一次锁段持有时长；op 不在枚举内归 other 防高基数。"""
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
    """记录一次回填尝试：成功按实际行数累加，失败也计数（outcome=failed）。"""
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