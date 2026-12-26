from __future__ import annotations

from typing import Any

from src.kernel.account_mirror_fields import (
    ACCOUNT_COLUMNS,
    MAX_REPORTED_ERRORS,
    protect_mirror_row,
)
from src.kernel.config import log

_TARGET_DOMAINS = ("runtime", "insight")


def _columns(cur, table: str) -> list[str]:
    cur.execute(f"SELECT * FROM {table} LIMIT 1")
    return [str(d[0]) for d in (getattr(cur, "description", None) or [])]


def _row_id(columns: list[str], row) -> str:
    try:
        idx = columns.index("id")
        return str(row[idx] or "")
    except (ValueError, IndexError, TypeError):
        return ""


def read_source_account_rows(source_cursor_factory) -> dict:
    src = source_cursor_factory()
    try:
        src_cols = _columns(src, "grape_accounts")
        src.execute("SELECT * FROM grape_accounts")
        rows = list(src.fetchall())
    finally:
        src.close()
    ids = [_row_id(src_cols, row) for row in rows]
    return {
        "columns": src_cols,
        "rows": rows,
        "ids": [rid for rid in ids if rid],
    }


def prepare_account_mirror_rows(source_columns, source_rows, *, domain: str,
                                protect: bool = True) -> dict:
    from src.kernel.otel import feature_span
    from src.kernel.profiling import feature_profile

    if domain not in _TARGET_DOMAINS:
        return {
            "rows": [],
            "read": len(list(source_rows or [])),
            "skipped": len(list(source_rows or [])),
            "failed": len(list(source_rows or [])),
            "errors": [{"id": "", "reason": "unknown_target_domain"}],
            "status": "error",
            "detail": f"unknown target domain: {domain}",
        }
    with feature_span(
        "account_mirror.prepare", {"domain": domain, "protect": bool(protect)}
    ), feature_profile(
        {"feature": "account_mirror", "operation": "prepare", "domain": domain}
    ):
        out = _prepare_rows_impl(source_columns, source_rows, domain, protect)
        status = out["status"]
        from src.kernel import account_mirror_metrics
        account_mirror_metrics.record_operation(
            domain, "prepare", status, read=out.get("read", 0),
            skipped=out.get("skipped", 0), failed=out.get("failed", 0),
        )
        log.info(
            f"account_mirror prepare domain={domain} status={status} "
            f"read={out.get('read', 0)} skipped={out.get('skipped', 0)} "
            f"failed={out.get('failed', 0)}"
        )
        if status in ("degraded", "error"):
            log.warning(
                f"account_mirror prepare degraded domain={domain} status={status} "
                f"detail={out.get('detail', '')}"
            )
        return out


def _prepare_rows_impl(source_columns, source_rows, domain: str, protect: bool) -> dict:
    src_cols = list(source_columns or [])
    raw_rows = list(source_rows or [])
    out: dict[str, Any] = {
        "rows": [],
        "read": len(raw_rows),
        "skipped": 0,
        "failed": 0,
        "errors": [],
        "status": "ok",
    }
    for raw in raw_rows:
        values = dict(zip(src_cols, raw))
        rid = str(values.get("id") or "")
        if not rid:
            out["skipped"] += 1
            out["failed"] += 1
            out["errors"].append({"id": "", "reason": "missing_id"})
            continue
        filtered = {c: values[c] for c in ACCOUNT_COLUMNS if c in values}
        if not protect:
            out["rows"].append(filtered)
            continue
        try:
            out["rows"].append(protect_mirror_row(domain, rid, filtered))
        except Exception as exc:
            out["skipped"] += 1
            out["failed"] += 1
            out["errors"].append({"id": rid, "reason": "encryption_unavailable"})
            log.warning(
                f"account_mirror prepare skipped domain={domain} id={rid} "
                f"reason=encryption_unavailable error={type(exc).__name__}"
            )
    if out["failed"] or out["skipped"]:
        out["status"] = "degraded"
    out["errors"] = out["errors"][:MAX_REPORTED_ERRORS]
    return out