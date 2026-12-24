from __future__ import annotations

import asyncio
import os
import threading
import time
from datetime import datetime, timezone

from src.kernel.config import log
from src.kernel.gsb import metrics as _gsb_metrics
from src.kernel.gsb.provider import get_service, is_remote_mode

SELFTEST_INTERVAL = int(os.environ.get("GRAPE_GSB_SELFTEST_INTERVAL", "300"))

SELFTEST_FAILING_ROUNDS = 2

_PROBES = (
    ("runtime", "get_runtimes"),
    ("insight", "aggregate_runtime_stats"),
)

_STATE_LOCK = threading.Lock()
_STATE: dict[str, dict] = {}


def selftest_enabled() -> bool:
    if os.environ.get("GRAPE_GSB_SELFTEST", "").strip().lower() in ("0", "false", "off"):
        return False
    return is_remote_mode()


def _iso(ts: float | None) -> str:
    if not ts:
        return ""
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


def _record(service: str, method: str, err: str | None) -> int:
    now = time.time()
    with _STATE_LOCK:
        row = _STATE.setdefault(service, {
            "result": "unknown", "last_run_at": 0.0, "last_success_at": 0.0,
            "consecutive_failures": 0, "last_error": "",
        })
        row["last_run_at"] = now
        if err:
            row["result"] = err
            row["last_error"] = err
            row["consecutive_failures"] += 1
        else:
            row["result"] = "ok"
            row["last_error"] = ""
            row["last_success_at"] = now
            row["consecutive_failures"] = 0
        consecutive = row["consecutive_failures"]
    if err:
        _gsb_metrics.observe_selftest_failure(service, method)
    _gsb_metrics.set_selftest_consecutive(service, consecutive)
    _gsb_metrics.set_selftest_failing(service, consecutive >= SELFTEST_FAILING_ROUNDS)
    return consecutive


def selftest_snapshot() -> dict:
    with _STATE_LOCK:
        rows = {svc: dict(row) for svc, row in _STATE.items()}
    return {
        svc: {
            "result": row["result"],
            "consecutive_failures": row["consecutive_failures"],
            "last_run_at": _iso(row["last_run_at"]),
            "last_success_at": _iso(row["last_success_at"]),
            "last_error": row["last_error"],
        }
        for svc, row in rows.items()
    }


def failing_services(threshold: int = SELFTEST_FAILING_ROUNDS) -> list[str]:
    with _STATE_LOCK:
        rows = {svc: row["consecutive_failures"] for svc, row in _STATE.items()}
    return sorted(svc for svc, rounds in rows.items() if int(rounds or 0) >= threshold)


def reset_selftest_state() -> None:
    with _STATE_LOCK:
        _STATE.clear()


def run_selftest_once() -> dict:
    result: dict[str, str] = {}
    for service, method in _PROBES:
        try:
            svc = get_service(service)
            getattr(svc, method)()
            result[service] = "ok"
            _record(service, method, None)
        except Exception as exc:
            result[service] = type(exc).__name__
            _record(service, method, type(exc).__name__)
            log.warning(f"GSB selftest failed: service={service} method={method} err={type(exc).__name__}: {exc}")
    return result


async def gsb_selftest_loop(interval: int | None = None) -> None:
    if not selftest_enabled():
        return
    wait = interval or SELFTEST_INTERVAL
    log.info(f"GSB selftest loop started (interval={wait}s, mode=remote)")
    while True:
        try:
            result = await asyncio.to_thread(run_selftest_once)
            if all(v == "ok" for v in result.values()):
                log.info(f"GSB selftest ok: {result}")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning(f"GSB selftest loop error: {type(exc).__name__}: {exc}")
        await asyncio.sleep(wait)
