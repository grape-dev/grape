from __future__ import annotations

import threading
from typing import Any, Iterable

FAIL_METRIC = "grape_event_cascade_converge_failed_total"
DEGRADED_METRIC = "grape_event_cascade_converge_degraded_total"
RAW_CURSOR_METRIC = "grape_event_cascade_raw_cursor_total"
SOURCELESS_METRIC = "grape_event_cascade_sourceless_compensation"
REPORT_METRIC = "grape_event_terminal_report_total"

FAIL_REASONS = ("unknown_column", "no_writable_columns", "lock_conflict",
                "db_error", "unknown")
FAIL_STAGES = ("prepare", "update", "guard", "cascade_failure_phase")
REPORT_OUTCOMES = ("backfilled", "compensated", "compensated_attributed")
RAW_CURSOR_TYPES = ("Cursor", "DictCursor", "SSCursor", "SSDictCursor", "other")

_LOCK = threading.Lock()
_INSTALLS: list[dict] = []


def install(registry: Any) -> bool:
    with _LOCK:
        if any(inst["registry"] is registry for inst in _INSTALLS):
            return False
        try:
            from prometheus_client import Counter, Gauge

            _inst = {
                "registry": registry,
                "failed": Counter(
                    FAIL_METRIC,
                    "Event cascade terminal convergence failures by enum reason/stage.",
                    ["reason", "stage"],
                    registry=registry,
                ),
                "degraded": Counter(
                    DEGRADED_METRIC,
                    "Event cascade terminal convergence degraded to writing existing "
                    "columns only (missing cascade_* columns).",
                    ["missing"],
                    registry=registry,
                ),
                "raw_cursor": Counter(
                    RAW_CURSOR_METRIC,
                    "Event cascade terminal write point received a raw pymysql cursor "
                    "without the ?->%s dialect layer (Issue #4350).",
                    ["cursor_type"],
                    registry=registry,
                ),
                "sourceless": Gauge(
                    SOURCELESS_METRIC,
                    "Synthetic cascade compensation terminals without original error "
                    "evidence currently in the release-check window (Issue #6669).",
                    registry=registry,
                ),
                "report": Counter(
                    REPORT_METRIC,
                    "Event terminal reports by outcome (backfilled/compensated).",
                    ["outcome"],
                    registry=registry,
                ),
            }
        except ValueError:
            return False
        _INSTALLS.append(_inst)
        return True


def classify_failure(detail) -> str:
    text = "" if detail is None else str(detail)
    low = text.lower()
    if "no writable column" in low:
        return "no_writable_columns"
    if "1054" in low or "unknown column" in low or "no such column" in low:
        return "unknown_column"
    if "1205" in low or "1213" in low or "lock wait timeout" in low or "deadlock" in low:
        return "lock_conflict"
    if text:
        return "db_error"
    return "unknown"


def _norm_reason(reason) -> str:
    r = (reason or "").strip().lower()
    return r if r in FAIL_REASONS else "unknown"


def _norm_stage(stage) -> str:
    s = (stage or "").strip().lower()
    return s if s in FAIL_STAGES else "update"


def cursor_type_label(cursor_type) -> str:
    t = str(cursor_type or "").strip()
    return t if t in RAW_CURSOR_TYPES else "other"


MISSING_LABEL_MAX_CHARS = 96


def missing_label(columns: Iterable[str] | None) -> str:
    _cols = sorted({str(c).strip() for c in (columns or ()) if str(c).strip()})
    if not _cols:
        return "-"
    return ",".join(_cols)[:MISSING_LABEL_MAX_CHARS]


def observe_failed(reason, stage: str = "update") -> dict:
    r = _norm_reason(reason)
    s = _norm_stage(stage)
    with _LOCK:
        for inst in _INSTALLS:
            try:
                inst["failed"].labels(reason=r, stage=s).inc()
            except Exception:
                pass
    return {"reason": r, "stage": s}


def observe_degraded(missing_columns: Iterable[str] | None) -> str:
    label = missing_label(missing_columns)
    with _LOCK:
        for inst in _INSTALLS:
            try:
                inst["degraded"].labels(missing=label).inc()
            except Exception:
                pass
    return label


def observe_raw_cursor(cursor_type) -> str:
    label = cursor_type_label(cursor_type)
    with _LOCK:
        for inst in _INSTALLS:
            try:
                inst["raw_cursor"].labels(cursor_type=label).inc()
            except Exception:
                return label
    return label


def set_sourceless(count: int = 0) -> int:
    try:
        _n = max(0, int(count))
    except (TypeError, ValueError):
        _n = 0
    with _LOCK:
        for inst in _INSTALLS:
            try:
                inst["sourceless"].set(_n)
            except Exception:
                pass
    return _n


def observe_report(*, backfilled: bool = False, attributed: bool = False) -> str:
    if backfilled:
        label = "backfilled"
    elif attributed:
        label = "compensated_attributed"
    else:
        label = "compensated"
    with _LOCK:
        for inst in _INSTALLS:
            try:
                inst["report"].labels(outcome=label).inc()
            except Exception:
                pass
    return label


def reset() -> None:
    with _LOCK:
        _INSTALLS.clear()
