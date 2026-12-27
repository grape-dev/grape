from __future__ import annotations

import threading
from typing import Any

DEDUP_FAILED_METRIC = "grape_issue_create_dedup_failed_total"

DEDUP_FAIL_CODES = ("401", "403", "429", "4xx", "5xx", "nocode")

_LOCK = threading.Lock()
_INSTALLS: list[dict] = []


def normalize_dedup_fail_code(code) -> str:
    try:
        c = int(code or 0)
    except (TypeError, ValueError):
        c = 0
    if c == 401:
        return "401"
    if c == 403:
        return "403"
    if c == 429:
        return "429"
    if 500 <= c < 600:
        return "5xx"
    if 400 <= c < 500:
        return "4xx"
    return "nocode"


def install(registry: Any) -> bool:
    with _LOCK:
        if any(inst["registry"] is registry for inst in _INSTALLS):
            return False
        try:
            from prometheus_client import Counter

            _inst = {
                "registry": registry,
                "failed": Counter(
                    DEDUP_FAILED_METRIC,
                    "Issue-create preflight dedup probe failures by upstream code "
                    "(401/403/429/4xx/5xx/nocode).",
                    ["code"],
                    registry=registry,
                ),
            }
        except ValueError:
            return False
        _INSTALLS.append(_inst)
        return True


def observe_dedup_failed(code) -> str:
    label = normalize_dedup_fail_code(code)
    with _LOCK:
        for inst in _INSTALLS:
            inst["failed"].labels(code=label).inc()
    return label
