from __future__ import annotations

import logging
import threading
from typing import Any

log = logging.getLogger(__name__)

OPERATIONS_METRIC = "grape_account_mirror_operations_total"
ROWS_METRIC = "grape_account_mirror_rows_total"
STATUS_METRIC = "grape_account_mirror_status"

_DOMAINS = ("runtime", "insight")
_OPERATIONS = ("apply", "revert", "status", "prepare")
_STATUSES = ("ok", "dry_run", "degraded", "error", "unknown")
_STATUS_BUCKETS = _STATUSES + ("other",)
_ROW_RESULTS = ("read", "inserted", "updated", "reverted", "skipped", "failed")

_LOCK = threading.Lock()
_INSTALLS: list[dict[str, Any]] = []


def _norm(value: Any, allowed: tuple[str, ...]) -> str:
    text = str(value or "").strip().lower()
    return text if text in allowed else "other"


def install(registry: Any) -> bool:
    with _LOCK:
        if any(inst["registry"] is registry for inst in _INSTALLS):
            return False
        try:
            from prometheus_client import Counter, Gauge

            inst = {
                "registry": registry,
                "operations": Counter(
                    OPERATIONS_METRIC,
                    "Account mirror apply/revert/status operations by domain, operation and status.",
                    ["domain", "operation", "status"],
                    registry=registry,
                ),
                "rows": Counter(
                    ROWS_METRIC,
                    "Account mirror row counts by domain, operation and result "
                    "(read/inserted/updated/reverted/skipped/failed).",
                    ["domain", "operation", "result"],
                    registry=registry,
                ),
                "status": Gauge(
                    STATUS_METRIC,
                    "Account mirror current operation status by domain (one active status per domain).",
                    ["domain", "status"],
                    registry=registry,
                ),
            }
        except (ImportError, ValueError) as exc:
            log.debug(f"account_mirror_metrics install skipped: {exc}")
            return False
        _INSTALLS.append(inst)
        return True


def reset_installs() -> None:
    with _LOCK:
        _INSTALLS.clear()


def record_operation(domain: Any, operation: Any, status: Any, *,
                     read: int = 0, inserted: int = 0, updated: int = 0,
                     reverted: int = 0, skipped: int = 0, failed: int = 0) -> None:
    dom = _norm(domain, _DOMAINS)
    op = _norm(operation, _OPERATIONS)
    stat = _norm(status, _STATUSES)
    counts = {
        "read": int(read or 0),
        "inserted": int(inserted or 0),
        "updated": int(updated or 0),
        "reverted": int(reverted or 0),
        "skipped": int(skipped or 0),
        "failed": int(failed or 0),
    }
    with _LOCK:
        insts = list(_INSTALLS)
    for inst in insts:
        try:
            inst["operations"].labels(domain=dom, operation=op, status=stat).inc()
            for bucket in _STATUS_BUCKETS:
                inst["status"].labels(domain=dom, status=bucket).set(0)
            inst["status"].labels(domain=dom, status=stat).set(1)
            for result, count in counts.items():
                if count > 0:
                    inst["rows"].labels(domain=dom, operation=op, result=result).inc(count)
        except (ValueError, TypeError, AttributeError, RuntimeError) as exc:
            log.debug(f"account_mirror_metrics record skipped: {exc}")