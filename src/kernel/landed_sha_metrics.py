from __future__ import annotations

import logging
import threading
from typing import Any

_STATUS_VALUES = (
    "matched", "tree_matched", "mismatch", "unknown", "unverified",
)
_DECISION_VALUES = ("passed", "alarmed", "blocked", "unverified", "unknown")
_SOURCE_OUTCOME_VALUES = ("consistent", "mismatch", "unresolved")

STATUS_TOTAL_METRIC = "grape_landed_sha_status_total"
SOURCE_SNAPSHOT_TOTAL_METRIC = "grape_landed_sha_source_snapshot_total"

_log = logging.getLogger("devops-bot")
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
                "status": Counter(
                    STATUS_TOTAL_METRIC,
                    "Landed-sha reconciliation verdicts by status and gate "
                    "decision (matched/tree_matched/mismatch/unknown/unverified).",
                    ["status", "decision"],
                    registry=registry,
                ),
                "source_snapshot": Counter(
                    SOURCE_SNAPSHOT_TOTAL_METRIC,
                    "Pre-merge source snapshot evaluations by outcome "
                    "(consistent/mismatch/unresolved).",
                    ["outcome"],
                    registry=registry,
                ),
            }
        except Exception as _e:
            _log.debug(f"landed_sha_metrics: install skipped: {_e}")
            return False
        _INSTALLS.append(_inst)
        return True


def _norm(value, allowed: tuple[str, ...], fallback: str) -> str:
    v = str(value or "").strip().lower()
    return v if v in allowed else fallback


def observe_landed_status(status: str, decision: str) -> None:
    s = _norm(status, _STATUS_VALUES, "unknown")
    d = _norm(decision, _DECISION_VALUES, "unknown")
    with _LOCK:
        for inst in _INSTALLS:
            try:
                inst["status"].labels(status=s, decision=d).inc()
            except Exception as _e:
                _log.debug(f"landed_sha_metrics: status inc failed: {_e}")


def observe_source_snapshot(mismatch: bool, unresolved: bool) -> None:
    if unresolved:
        outcome = "unresolved"
    elif mismatch:
        outcome = "mismatch"
    else:
        outcome = "consistent"
    with _LOCK:
        for inst in _INSTALLS:
            try:
                inst["source_snapshot"].labels(outcome=outcome).inc()
            except Exception as _e:
                _log.debug(f"landed_sha_metrics: source_snapshot inc failed: {_e}")
