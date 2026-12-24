from __future__ import annotations

import logging
import threading
from typing import Any

FAILURES_METRIC = "grape_obs_op_failures_total"
DURATION_METRIC = "grape_obs_op_duration_seconds"

_log = logging.getLogger("devops-bot")

OPS = ("put", "put_file", "get", "get_file", "copy", "delete", "delete_prefix", "list", "sign")

KINDS = ("denied", "missing", "upstream", "error")

_LOCK = threading.Lock()
_INSTALLS: list[dict] = []


def install(registry: Any) -> bool:
    with _LOCK:
        if any(inst["registry"] is registry for inst in _INSTALLS):
            return False
        try:
            from prometheus_client import Counter, Histogram

            _inst = {
                "registry": registry,
                "failures": Counter(
                    FAILURES_METRIC,
                    "OBS operation failures by op, HTTP status and failure kind.",
                    ["op", "status", "kind"],
                    registry=registry,
                ),
                "duration": Histogram(
                    DURATION_METRIC,
                    "OBS operation duration in seconds by op (its _count is the op request total).",
                    ["op"],
                    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30),
                    registry=registry,
                ),
            }
        except Exception as _e:
            _log.debug(f"obs_metrics: install skipped: {_e}")
            return False
        _INSTALLS.append(_inst)
        return True


def op_of(op: str) -> str:
    raw = str(op or "").strip().lower()
    return raw if raw in OPS else "other"


def kind_of(kind: str) -> str:
    raw = str(kind or "").strip().lower()
    return raw if raw in KINDS else "error"


def status_of(status) -> str:
    try:
        st = int(status or 0)
    except (TypeError, ValueError):
        return "other"
    return str(st) if 100 <= st <= 599 else "0"


def observe_failure(op: str, status, kind: str) -> None:
    labels = (op_of(op), status_of(status), kind_of(kind))
    with _LOCK:
        for inst in _INSTALLS:
            try:
                inst["failures"].labels(op=labels[0], status=labels[1], kind=labels[2]).inc()
            except Exception as _e:
                _log.debug(f"obs_metrics: failure counter inc failed: {_e}")


def observe_duration(op: str, seconds: float) -> None:
    op_name = op_of(op)
    try:
        value = max(0.0, float(seconds or 0.0))
    except (TypeError, ValueError):
        value = 0.0
    with _LOCK:
        for inst in _INSTALLS:
            try:
                inst["duration"].labels(op=op_name).observe(value)
            except Exception as _e:
                _log.debug(f"obs_metrics: duration observe failed: {_e}")
