from __future__ import annotations

import threading
from typing import Any

PR_READ_FAIL_TOTAL_METRIC = "grape_pr_read_fail_total"

_LOCK = threading.Lock()
_INSTALLS: list[dict] = []


def normalize_status(status_code: Any) -> str:
    try:
        return str(int(status_code))
    except (TypeError, ValueError):
        return "unknown"


def install(registry: Any) -> bool:
    with _LOCK:
        if any(inst["registry"] is registry for inst in _INSTALLS):
            return False
        try:
            from prometheus_client import Counter
            _inst = {
                "registry": registry,
                "failed": Counter(
                    PR_READ_FAIL_TOTAL_METRIC,
                    "PR detail/comment read failures by repo/pr/operation/status "
                    "(Issue #7549).",
                    ["repo_key", "pr_number", "operation", "status_code"],
                    registry=registry,
                ),
            }
        except ValueError:
            return False
        _INSTALLS.append(_inst)
        return True


def observe_failure(repo_key: str, pr_number: Any, operation: str,
                    status_code: Any) -> None:
    with _LOCK:
        insts = list(_INSTALLS)
    if not insts:
        return
    labels = {
        "repo_key": str(repo_key or ""),
        "pr_number": str(pr_number or "").strip().lstrip("#"),
        "operation": str(operation or ""),
        "status_code": normalize_status(status_code),
    }
    for inst in insts:
        try:
            inst["failed"].labels(**labels).inc()
        except (ValueError, KeyError, AttributeError) as _exc:
            from src.kernel.config import log
            log.debug(f"pr_read_metrics: observe skipped: {_exc}")
