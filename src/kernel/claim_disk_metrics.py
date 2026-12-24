from __future__ import annotations

import threading
from typing import Any

SKIP_REASONS = ("low_avail", "low_inode", "stale", "cleanup_failed")
SKIP_TOTAL_METRIC = "grape_claim_skip_disk_total"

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
                "skipped": Counter(
                    SKIP_TOTAL_METRIC,
                    "Claim attempts skipped/observed by the disk capacity guard "
                    "(reason: low_avail/low_inode/stale/cleanup_failed).",
                    ["host", "reason"],
                    registry=registry,
                ),
            }
        except ValueError:
            return False
        _INSTALLS.append(_inst)
        return True


def _norm_reason(reason) -> str:
    r = (reason or "").strip().lower()
    return r if r in SKIP_REASONS else "unknown"


def observe_skip(host: str = "", reason: str = "") -> str:
    r = _norm_reason(reason)
    h = str(host or "").strip() or "unknown"
    with _LOCK:
        for inst in _INSTALLS:
            inst["skipped"].labels(host=h, reason=r).inc()
    return r
