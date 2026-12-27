from __future__ import annotations

import threading
from typing import Any

from src.kernel.config import log

ORPHAN_SANDBOX_RUNNING_METRIC = "grape_orphan_sandbox_running_total"
TASK_STATE_DESYNC_METRIC = "grape_task_state_desync_total"
SANDBOX_SLOT_LEAKED_METRIC = "grape_sandbox_slot_leaked_total"
ORPHAN_SWEEP_FAILURE_METRIC = "grape_orphan_sweep_failure_total"

_LABEL_NAMES = {
    "orphan": "reason",
    "desync": "reason",
    "leaked": "reason",
    "failed": "segment",
}

_LOCK = threading.Lock()
_INSTALLS: list[dict] = []


def install(registry: Any) -> bool:
    with _LOCK:
        if any(inst["registry"] is registry for inst in _INSTALLS):
            return False
        try:
            from prometheus_client import Counter

            _inst = {
                "registry": registry,
                "orphan": Counter(
                    ORPHAN_SANDBOX_RUNNING_METRIC,
                    "Sandbox ledger rows still open while their task is terminal/missing "
                    "and last activity exceeded the threshold.",
                    ["reason"], registry=registry),
                "desync": Counter(
                    TASK_STATE_DESYNC_METRIC,
                    "Tasks whose sandbox reached a terminal state (or worker reported) "
                    "but task state stayed non-terminal.",
                    ["reason"], registry=registry),
                "leaked": Counter(
                    SANDBOX_SLOT_LEAKED_METRIC,
                    "Provider sandbox slots still held after an orphan reclaim attempt.",
                    ["reason"], registry=registry),
                "failed": Counter(
                    ORPHAN_SWEEP_FAILURE_METRIC,
                    "Reconcile sweeper segments that failed this round; a segment failure "
                    "makes an empty round indistinguishable from a healthy one.",
                    ["segment"], registry=registry),
            }
        except ValueError:
            return False
        _INSTALLS.append(_inst)
        return True


def _norm(label) -> str:
    return str(label or "unknown").strip().lower()[:64] or "unknown"


def _inc(key: str, label: str) -> None:
    with _LOCK:
        for inst in _INSTALLS:
            try:
                inst[key].labels(**{_LABEL_NAMES[key]: _norm(label)}).inc()
            except Exception as _e:
                log.debug(f"sandbox_orphan_metrics.{key} skipped: {_e}")


def record_orphan_sandbox_running(reason="") -> None:
    _inc("orphan", reason)


def record_task_state_desync(reason="") -> None:
    _inc("desync", reason)


def record_sandbox_slot_leaked(reason="") -> None:
    _inc("leaked", reason)


def record_sweep_failure(segment="") -> None:
    _inc("failed", segment)
