import asyncio
import time
from fastapi import APIRouter, Request
from src.kernel.owner_db import db_pair
from src.kernel.config import log

router = APIRouter(prefix="/api/latency", tags=["latency"])

_last_cleanup = 0
_CLEANUP_INTERVAL = 6 * 3600
# 来源=五源登记：<undecided: 需要 api_latency_log 生产增长量与查询性能保留期测量>。
# INSUFFICIENT DATA TO VERIFY。登记见 docs/10-design/observability/pending-values.md。
_CLEANUP_RETENTION_DAYS = 7
_MAX_ROWS = 5000
_INSERT_FAILED = None


def _insert_failed_counter():
    global _INSERT_FAILED
    if _INSERT_FAILED is None:
        try:
            from prometheus_client import Counter
            from src.domains.insight.observability import registry
            _INSERT_FAILED = Counter(
                "grape_api_latency_insert_failed_total",
                "Frontend latency entries dropped before or during insert",
                registry=registry)
        except Exception as e:
            log.debug(f"latency insert failure metric skipped: {e}")
            _INSERT_FAILED = False
    return _INSERT_FAILED


def _maybe_cleanup():
    global _last_cleanup
    now = time.time()
    if now - _last_cleanup < _CLEANUP_INTERVAL:
        return
    _last_cleanup = now
    try:
        from src.kernel.mysql_compat import get_db_backend
        is_mysql = get_db_backend() == "mysql"
        db, lock = db_pair("insight")
        with lock:
            c = db.cursor()
            time_expr = (
                f"NOW() - INTERVAL {_CLEANUP_RETENTION_DAYS} DAY"
                if is_mysql
                else f"datetime('now', '-{_CLEANUP_RETENTION_DAYS} days')"
            )
            c.execute(f"DELETE FROM api_latency_log WHERE created_at < {time_expr}")
            count = c.execute("SELECT COUNT(*) FROM api_latency_log").fetchone()[0]
            if count > _MAX_ROWS:
                excess = count - _MAX_ROWS
                c.execute(
                    f"DELETE FROM api_latency_log WHERE id IN "
                    f"(SELECT id FROM (SELECT id FROM api_latency_log ORDER BY id ASC LIMIT {excess}) t)"
                )
                log.info(f"Latency log trimmed: {excess} oldest records removed (count was {count})")
            db.commit()
    except Exception as e:
        log.warning(f"Latency log cleanup failed: {e}")


def _insert_latency_entries(entries):
    db, lock = db_pair("insight")
    inserted = 0
    failed = 0
    first_error = ""
    with lock:
        c = db.cursor()
        for e in entries:
            try:
                method = str(e.get("method", ""))
                url = str(e.get("url", ""))
                status = int(e.get("status", 0))
                duration_ms = int(e.get("durationMs", 0))
            except (AttributeError, TypeError, ValueError, KeyError) as exc:
                failed += 1
                first_error = first_error or f"invalid entry: {type(exc).__name__}: {exc}"
                continue
            try:
                c.execute(
                    "INSERT INTO api_latency_log (method, path, status, duration_ms, source) "
                    "VALUES (?, ?, ?, ?, 'frontend')",
                    (method, url, status, duration_ms),
                )
                inserted += 1
            except Exception as exc:
                failed += 1
                first_error = first_error or f"insert failed: {type(exc).__name__}: {exc}"
        db.commit()
    if failed:
        counter = _insert_failed_counter()
        if counter:
            try:
                counter.inc(failed)
            except Exception:
                pass
        log.warning(f"Latency report dropped {failed} entries (inserted={inserted}): {first_error}")
    return inserted


@router.post("/report")
async def report_latency(request: Request):
    _maybe_cleanup()

    try:
        body = await request.json()
    except Exception:
        return {"ok": False, "error": "invalid json"}

    entries = body.get("entries", [])
    if not entries or len(entries) > 100:
        return {"ok": False, "error": "empty or too many entries"}

    try:
        inserted = await asyncio.to_thread(_insert_latency_entries, entries)
    except Exception as e:
        return {"ok": False, "error": str(e)}

    return {"ok": True, "count": inserted}