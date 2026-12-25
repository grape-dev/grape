from __future__ import annotations

import re
import threading
from typing import Any

CALLER_FAIL_TOTAL_METRIC = "grape_issue_read_caller_fail_total"

_LOCK = threading.Lock()
_INSTALLS: list[dict] = []

_DIGITS = re.compile(r"^\d+$")


def normalize_operation(operation: str = "") -> str:
    text = str(operation or "").strip()
    if not text:
        return "read"
    parts = text.split("/")
    return "/".join("_" if _DIGITS.match(p) else p for p in parts)


def normalize_status(status_code: Any) -> str:
    try:
        code = int(status_code)
    except (TypeError, ValueError):
        return "unknown"
    return str(code)


def install(registry: Any) -> bool:
    with _LOCK:
        if any(inst["registry"] is registry for inst in _INSTALLS):
            return False
        try:
            from prometheus_client import Counter

            _inst = {
                "registry": registry,
                "failed": Counter(
                    CALLER_FAIL_TOTAL_METRIC,
                    "Caller-scoped permanent issue-read failures "
                    "by repo/status/operation (Issue #6814).",
                    ["repo_key", "status_code", "operation"],
                    registry=registry,
                ),
            }
        except ValueError:
            return False
        _INSTALLS.append(_inst)
        return True


def observe(repo_key: str, status_code: Any, operation: str = "") -> None:
    with _LOCK:
        insts = list(_INSTALLS)
    if not insts:
        return
    labels = {
        "repo_key": str(repo_key or ""),
        "status_code": normalize_status(status_code),
        "operation": normalize_operation(operation),
    }
    for inst in insts:
        try:
            inst["failed"].labels(**labels).inc()
        except (ValueError, KeyError, AttributeError):
            continue
