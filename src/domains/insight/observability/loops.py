from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

log = logging.getLogger(__name__)

KNOWN = ("obs_alert", "obs_gap", "obs_rollup", "obs_sample", "obs_log_cleanup",
         "obs_alert_retention", "obs_usage_archive", "obs_trace_stamp",
         "obs_log_patrol", "pipeline_advance", "obs_repo_pipeline")

_STATE: Dict[str, Dict[str, Any]] = {}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _st(name: str) -> Dict[str, Any]:
    st = _STATE.get(name)
    if st is None:
        st = {"loop": name, "runs": 0, "failures": 0, "consecutive_failures": 0,
              "last_success_at": "", "last_error": "", "last_error_at": ""}
        _STATE[name] = st
    return st


_PROM: Optional[Dict[str, Any]] = None


def _prom():
    global _PROM
    if _PROM is None:
        try:
            from prometheus_client import Counter, Gauge
            from src.domains.insight.observability import registry
            _PROM = {
                "runs": Counter("grape_obs_loop_runs_total", "后台循环执行次数", ["loop"], registry=registry),
                "failures": Counter("grape_obs_loop_failures_total", "后台循环失败次数", ["loop"], registry=registry),
                "consecutive": Gauge("grape_obs_loop_consecutive_failures",
                                     "后台循环连续失败次数（0=健康）", ["loop"], registry=registry),
                "last_ok": Gauge("grape_obs_loop_last_success_unixtime",
                                 "后台循环上次成功的时间戳（秒）", ["loop"], registry=registry),
            }
        except Exception as e:
            log.debug(f"obs loops: prometheus wiring skipped: {e}")
            _PROM = {}
    return _PROM


def beat(name: str) -> None:
    st = _st(name)
    st["runs"] += 1
    st["consecutive_failures"] = 0
    st["last_success_at"] = _now_iso()
    p = _prom()
    if p:
        try:
            p["runs"].labels(loop=name).inc()
            p["consecutive"].labels(loop=name).set(0)
            p["last_ok"].labels(loop=name).set(datetime.now(timezone.utc).timestamp())
        except Exception:
            pass


def fail(name: str, err: Any = "") -> None:
    st = _st(name)
    st["failures"] += 1
    st["consecutive_failures"] += 1
    st["last_error"] = str(err)[:300]
    st["last_error_at"] = _now_iso()
    p = _prom()
    if p:
        try:
            p["failures"].labels(loop=name).inc()
            p["consecutive"].labels(loop=name).set(st["consecutive_failures"])
        except Exception:
            pass


def snapshot() -> List[Dict[str, Any]]:
    now = datetime.now(timezone.utc)
    order = {n: i for i, n in enumerate(KNOWN)}
    out: List[Dict[str, Any]] = []
    for name in sorted(_STATE.keys(), key=lambda n: (order.get(n, 99), n)):
        st = dict(_STATE[name])
        stale = None
        if st["last_success_at"]:
            try:
                stale = round((now - datetime.fromisoformat(st["last_success_at"])).total_seconds(), 1)
            except Exception:
                stale = None
        st["seconds_since_success"] = stale
        st["healthy"] = (st["consecutive_failures"] == 0)
        out.append(st)
    return out


def reset() -> None:
    _STATE.clear()