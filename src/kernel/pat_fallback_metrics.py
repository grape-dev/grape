from __future__ import annotations

import logging
import threading
from typing import Any

log = logging.getLogger(__name__)

METRIC = "grape_pat_403_oauth_fallback_total"

REQUEST_METRIC = "grape_pat_403_oauth_fallback_request_total"

OUTCOME_OK = "ok"
OUTCOME_FAILED = "failed"
OUTCOME_UNMATCHED = "unmatched"

OUTCOMES = (OUTCOME_OK, OUTCOME_FAILED, OUTCOME_UNMATCHED)
REQUEST_OUTCOMES = (OUTCOME_OK, OUTCOME_FAILED)

_LOCK = threading.Lock()
_INSTALLS: list[dict] = []


def install(registry: Any) -> bool:
    with _LOCK:
        if any(inst.get("registry") is registry for inst in _INSTALLS):
            return False
        try:
            from prometheus_client import Counter
        except Exception as e:
            log.debug(f"pat_fallback_metrics: prometheus_client unavailable: {e}")
            return False
        try:
            counter = Counter(
                METRIC,
                "PAT 403 -> same-user OAuth fallback attempts (Issue #7347)",
                ("outcome",),
                registry=registry,
            )
            request_counter = Counter(
                REQUEST_METRIC,
                "PAT 403 -> OAuth fallback per logical request (Issue #7347)",
                ("outcome",),
                registry=registry,
            )
        except ValueError as e:
            log.debug(f"pat_fallback_metrics: register skipped: {e}")
            return False
        _INSTALLS.append({"registry": registry, "counter": counter,
                          "request_counter": request_counter})
        return True


def _inc(field: str, outcome: str) -> bool:
    with _LOCK:
        installs = list(_INSTALLS)
    if not installs:
        return False
    _hit = False
    for inst in installs:
        try:
            inst[field].labels(outcome=outcome).inc()
            _hit = True
        except Exception as e:
            log.debug(f"pat_fallback_metrics: record failed: {e}")
    return _hit


def record(outcome: str) -> bool:
    _outcome = str(outcome or "").strip().lower()
    if _outcome not in OUTCOMES:
        return False
    return _inc("counter", _outcome)


def record_request(outcome: str) -> bool:
    _outcome = str(outcome or "").strip().lower()
    if _outcome not in REQUEST_OUTCOMES:
        return False
    return _inc("request_counter", _outcome)
