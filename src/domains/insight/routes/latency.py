import time
from fastapi import APIRouter, Request
from src.kernel.owner_db import db_pair
from src.kernel.config import log

router = APIRouter(prefix="/api/latency", tags=["latency"])

_last_cleanup = 0
_CLEANUP_INTERVAL = 6 * 3600
_CLEANUP_RETENTION_DAYS = 7
_MAX_ROWS = 5000


def _maybe_cleanup():
    global _last_cleanup
    now = time.time()
    if now - _last_cleanup < _CLEANUP_INTERVAL:
        return
    _last_cleanup = now
    try:
        from src.kernel.mysql_compat import get_db_backend
        is_mysql = get_db_backend() == "mysql"
        with db_lock:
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
    db, _lock = db_pair("insight")
    inserted = 0
    with _lock:
        c = db.cursor()
        for e in entries:
            try:
                c.execute(
                    "INSERT INTO api_latency_log (method, path, status, duration_ms, source) "
                    "VALUES (?, ?, ?, ?, 'frontend')",
                    (str(e.get("method", "")), str(e.get("url", "")), int(e.get("status", 0)), int(e.get("durationMs", 0)))
                )
                inserted += 1
            except Exception:
                pass
        db.commit()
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