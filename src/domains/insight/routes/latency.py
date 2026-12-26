import json
import threading
import time
from collections import deque
from queue import Empty, Full, Queue

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from src.api.deps import get_current_user_or_api_key
from src.kernel.config import log
from src.kernel.owner_db import db_pair

router = APIRouter(prefix="/api/latency", tags=["latency"])

db, db_lock = db_pair("insight")

_last_cleanup = 0
_CLEANUP_INTERVAL = 6 * 3600
# 来源=五源登记：<undecided: 需要 api_latency_log 生产增长量与查询性能保留期测量>。
# INSUFFICIENT DATA TO VERIFY。登记见 docs/issue-8093/pending-values.md。
_CLEANUP_RETENTION_DAYS = 7
_MAX_ROWS = 5000

MAX_BODY_BYTES = 32 * 1024
MAX_ENTRIES = 100
MAX_URL_LEN = 256
MAX_DURATION_MS = 300000
ALLOWED_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"})
ALLOWED_ENTRY_FIELDS = frozenset({"url", "method", "status", "durationMs", "ts"})

_RATE_WINDOW = 60.0
_RATE_LIMIT = 120
_RATE_MAX_KEYS = 10000
_rate_lock = threading.Lock()
_rate_hits: dict[str, deque] = {}

_QUEUE_MAX = 1000
_BATCH_SIZE = 50
_FLUSH_INTERVAL = 1.0
_write_queue: Queue = Queue(maxsize=_QUEUE_MAX)
_writer_lock = threading.Lock()
_writer_started = False
_dropped_count = 0


def _client_ip(request: Request) -> str:
    peer = request.client.host if request.client else ""
    if peer in ("127.0.0.1", "::1"):
        real = (request.headers.get("x-real-ip") or "").strip()
        if real:
            return real
        fwd = (request.headers.get("x-forwarded-for") or "").strip()
        if fwd:
            return fwd.split(",")[-1].strip()
    return peer


def _rate_allow(key: str) -> bool:
    now = time.time()
    with _rate_lock:
        dq = _rate_hits.get(key)
        if dq is None:
            if len(_rate_hits) >= _RATE_MAX_KEYS:
                stale = [k for k, v in _rate_hits.items() if not v or now - v[-1] > _RATE_WINDOW]
                for k in stale:
                    del _rate_hits[k]
                if len(_rate_hits) >= _RATE_MAX_KEYS:
                    return False
            dq = deque()
            _rate_hits[key] = dq
        while dq and now - dq[0] > _RATE_WINDOW:
            dq.popleft()
        if len(dq) >= _RATE_LIMIT:
            return False
        dq.append(now)
        return True


def _validate_entry(e) -> dict | None:
    if not isinstance(e, dict):
        return None
    if set(e.keys()) - ALLOWED_ENTRY_FIELDS:
        return None
    method = e.get("method")
    if not isinstance(method, str):
        return None
    method = method.upper()
    if method not in ALLOWED_METHODS:
        return None
    url = e.get("url")
    if not isinstance(url, str):
        return None
    if not url.startswith("/") or url.startswith("//"):
        return None
    if len(url) > MAX_URL_LEN:
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in url):
        return None
    status = e.get("status")
    if isinstance(status, bool) or not isinstance(status, int):
        return None
    if status < 100 or status > 599:
        return None
    duration = e.get("durationMs")
    if isinstance(duration, bool) or not isinstance(duration, int):
        return None
    if duration < 0 or duration > MAX_DURATION_MS:
        return None
    ts = e.get("ts")
    if ts is not None and (isinstance(ts, bool) or not isinstance(ts, (int, float))):
        return None
    return {"method": method, "url": url, "status": status, "durationMs": duration}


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


def _insert_failed_counter():
    from src.domains.insight.observability import API_LATENCY_INSERT_FAILED_TOTAL
    return API_LATENCY_INSERT_FAILED_TOTAL


def _insert_latency_entries(entries):
    db, lock = db_pair("insight")
    inserted = 0
    failed = 0
    first_error = ""
    batch_rows = []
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
            batch_rows.append((method, url, status, duration_ms))
        if batch_rows:
            try:
                c.executemany(
                    "INSERT INTO api_latency_log (method, path, status, duration_ms, source) "
                    "VALUES (?, ?, ?, ?, 'frontend')",
                    batch_rows,
                )
                inserted += len(batch_rows)
            except Exception as exc:
                failed += len(batch_rows)
                first_error = first_error or f"insert failed: {type(exc).__name__}: {exc}"
        db.commit()
    if failed:
        counter = _insert_failed_counter()
        if counter:
            try:
                counter.inc(failed)
            except Exception:
                log.debug("suppressed exception")
        log.warning(f"Latency report dropped {failed} entries (inserted={inserted}): {first_error}")
    return inserted


def _writer_loop():
    while True:
        batch = []
        try:
            batch.append(_write_queue.get(timeout=_FLUSH_INTERVAL))
        except Empty:
            log.debug("suppressed exception")
        while len(batch) < _BATCH_SIZE:
            try:
                batch.append(_write_queue.get_nowait())
            except Empty:
                break
        if batch:
            try:
                _insert_latency_entries(batch)
            except Exception as e:
                log.warning(f"Latency log insert failed: {e}")
        _maybe_cleanup()


def _ensure_writer() -> None:
    global _writer_started
    if _writer_started:
        return
    with _writer_lock:
        if _writer_started:
            return
        threading.Thread(target=_writer_loop, name="latency-writer", daemon=True).start()
        _writer_started = True


def _enqueue(entries: list[dict]) -> tuple[int, int]:
    global _dropped_count
    _ensure_writer()
    accepted = 0
    for e in entries:
        try:
            _write_queue.put_nowait(e)
            accepted += 1
        except Full:
            _dropped_count += 1
    return accepted, _dropped_count


@router.post("/report")
async def report_latency(request: Request, user: dict = Depends(get_current_user_or_api_key)):
    if not _rate_allow(_client_ip(request)):
        return JSONResponse(status_code=429, content={"ok": False, "error": "rate limited"})

    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            declared = int(content_length)
        except ValueError:
            return JSONResponse(status_code=400, content={"ok": False, "error": "invalid content-length"})
        if declared > MAX_BODY_BYTES:
            return JSONResponse(status_code=413, content={"ok": False, "error": "payload too large"})

    raw = await request.body()
    if len(raw) > MAX_BODY_BYTES:
        return JSONResponse(status_code=413, content={"ok": False, "error": "payload too large"})

    try:
        body = json.loads(raw)
    except Exception:
        return JSONResponse(status_code=400, content={"ok": False, "error": "invalid json"})

    if not isinstance(body, dict) or set(body.keys()) - {"entries"}:
        return JSONResponse(status_code=400, content={"ok": False, "error": "invalid payload"})

    entries = body.get("entries")
    if not isinstance(entries, list) or not entries or len(entries) > MAX_ENTRIES:
        return JSONResponse(status_code=400, content={"ok": False, "error": "empty or too many entries"})

    valid = []
    for e in entries:
        item = _validate_entry(e)
        if item is None:
            return JSONResponse(status_code=400, content={"ok": False, "error": "invalid entry"})
        valid.append(item)

    accepted, dropped = _enqueue(valid)
    return {"ok": True, "count": accepted, "dropped": dropped}
