from __future__ import annotations

import re
import threading
from typing import Any

FAILED_TOTAL_METRIC = "grape_issue_id_resolve_failed_total"
KIND_TABLE_MISSING = "table_missing"
KIND_OTHER = "other"
FAIL_KINDS = (KIND_TABLE_MISSING, KIND_OTHER)

_MYSQL_MISSING_TABLE_CODE = "1146"
_MISSING_ISSUE_PATTERNS = (
    re.compile(
        r"no\s+such\s+table:\s*(?:[A-Za-z_][\w$]*\.)?[\"'`]?(?:rt_)?issue[\"'`]?(?:\b|$)",
        re.IGNORECASE,
    ),
    re.compile(
        r"table\s+[\"'`]?(?:[^\"'`\s.]+\.)?[\"'`]?(?:rt_)?issue[\"'`]?\s+"
        r"(?:does\s+not\s+exist|doesn't\s+exist)",
        re.IGNORECASE,
    ),
)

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
                "failed": Counter(
                    FAILED_TOTAL_METRIC,
                    "GRAPE_ISSUE_ID resolve failures by enum kind (table_missing/other).",
                    ["kind"],
                    registry=registry,
                ),
            }
        except ValueError:
            return False
        _INSTALLS.append(_inst)
        return True


def classify_exception(exc) -> str:
    text = "" if exc is None else str(exc)
    for pattern in _MISSING_ISSUE_PATTERNS:
        if pattern.search(text):
            return KIND_TABLE_MISSING
    args = getattr(exc, "args", ()) or ()
    if args and str(args[0]) == _MYSQL_MISSING_TABLE_CODE and re.search(
            r"(?:^|[^A-Za-z0-9_])(?:rt_)?issue(?:$|[^A-Za-z0-9_])",
            text, re.IGNORECASE):
        return KIND_TABLE_MISSING
    return KIND_OTHER


def normalize_kind(kind) -> str:
    value = str(kind or "").strip().lower()
    return value if value in FAIL_KINDS else KIND_OTHER


def record(kind) -> str:
    normalized = normalize_kind(kind)
    with _LOCK:
        for inst in _INSTALLS:
            try:
                inst["failed"].labels(kind=normalized).inc()
            except Exception:
                pass
    return normalized


def report_exception(logger, exc, message) -> str:
    try:
        already = bool(getattr(exc, "_issue_id_resolve_reported", False))
    except Exception:
        already = False
    if already:
        return normalize_kind(classify_exception(exc))
    normalized = record(classify_exception(exc))
    if normalized == KIND_TABLE_MISSING:
        logger.error(message)
    else:
        logger.warning(message)
    try:
        setattr(exc, "_issue_id_resolve_reported", True)
    except Exception:
        pass
    return normalized
