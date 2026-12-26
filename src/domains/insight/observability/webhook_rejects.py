
from __future__ import annotations

import hashlib
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from src.kernel.config import log
from src.domains.insight.observability.bounded_writer import (
    QUEUE_MAXSIZE,
    BoundedRowWriter,
    writer_mode,
)

RETENTION_DAYS = 14
CLEANUP_INTERVAL_SEC = 3600

_DB_ENABLED, _SYNC_MODE = writer_mode("OBS_WEBHOOK_REJECTS")

REASONS = ("absent", "mismatch")

_INSERT_SQL = ("INSERT INTO grape_t_obs_webhook_rejects "
               "(id, repo_key, provider, event, ip, token_fp, expected_fp, reason, created_at) "
               "VALUES (?,?,?,?,?,?,?,?,?)")


def token_fingerprint(value: Any) -> str:
    v = str(value or "")
    if not v:
        return "absent"
    return "sha256:" + hashlib.sha256(v.encode("utf-8")).hexdigest()[:12]


def reject_reason(token: Any) -> str:
    return "mismatch" if str(token or "") else "absent"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _iso_before(seconds: float = 0, days: float = 0) -> str:
    delta = timedelta(seconds=seconds, days=days)
    return (datetime.now(timezone.utc) - delta).isoformat()


_WRITER = BoundedRowWriter(label="obs webhook rejects", insert_sql=_INSERT_SQL,
                          thread_name="obs-webhook-reject-writer", uuid_id=True)

def _write_rows(rows: List[tuple]) -> bool:
    return _WRITER.write_rows(rows)


def _row(repo_key: str, provider: str, event: str, ip: str,
         token_fp: str, expected_fp: str, reason: str) -> tuple:
    return (repo_key or "", provider or "", event or "", ip or "",
            token_fp or "", expected_fp or "", reason or "mismatch", _now_iso())


class _RejectRecorder(BoundedRowWriter):

    def __init__(self, maxsize: int = QUEUE_MAXSIZE) -> None:
        super().__init__(label="obs webhook rejects", insert_sql=_INSERT_SQL,
                         maxsize=maxsize, thread_name="obs-webhook-reject-writer",
                         uuid_id=True)

    def record(self, repo_key: str, provider: str = "", event: str = "", ip: str = "",
               token_fp: str = "", expected_fp: str = "", reason: str = "mismatch") -> bool:
        return self.enqueue(_row(repo_key, provider, event, ip, token_fp, expected_fp, reason))


_recorder: Optional[_RejectRecorder] = None
_recorder_lock = threading.Lock()


def _get_recorder() -> _RejectRecorder:
    global _recorder
    if _recorder is None:
        with _recorder_lock:
            if _recorder is None:
                _recorder = _RejectRecorder()
                _recorder.start()
    return _recorder


def record_reject(repo_key: str, provider: str = "", event: str = "", ip: str = "",
                  token: str = "", expected: str = "") -> bool:
    if not _DB_ENABLED:
        return False
    token_fp = token_fingerprint(token)
    expected_fp = token_fingerprint(expected)
    reason = reject_reason(token)
    try:
        from src.domains.insight.observability import WEBHOOK_TOKEN_MISMATCH_TOTAL
        WEBHOOK_TOKEN_MISMATCH_TOTAL.labels(repo=repo_key or "unknown").inc()
    except Exception as e:
        log.debug(f"obs webhook mismatch counter unavailable: {e}")
    if _SYNC_MODE:
        return _write_rows([_row(repo_key, provider, event, ip,
                                 token_fp, expected_fp, reason)])
    try:
        return _get_recorder().record(repo_key, provider, event, ip,
                                      token_fp, expected_fp, reason)
    except Exception as e:
        log.debug(f"obs webhook reject record failed: {e}")
        return False


def flush(timeout: float = 2.0) -> None:
    if _recorder is not None:
        _recorder.flush(timeout)


def stats() -> Dict[str, int]:
    return _recorder.stats() if _recorder is not None else {
        "queued": 0, "written": 0, "dropped": 0, "failed": 0}


def count_recent_split(cursor, window_sec: float = 60.0,
                       presence_sec: float = 900.0) -> Dict[str, int]:
    window_cutoff = _iso_before(seconds=window_sec)
    presence_cutoff = _iso_before(seconds=presence_sec)
    cursor.execute("SELECT repo_key,"
                   " SUM(CASE WHEN created_at >= ? THEN 1 ELSE 0 END)"
                   " FROM grape_t_obs_webhook_rejects"
                   " WHERE created_at >= ? GROUP BY repo_key",
                   (window_cutoff, presence_cutoff))
    out: Dict[str, int] = {}
    for row in cursor.fetchall() or []:
        out[str(row[0] or "")] = int(row[1] or 0)
    return out


def count_recent(cursor, window_sec: float = 60.0) -> Dict[str, int]:
    return count_recent_split(cursor, window_sec=window_sec, presence_sec=window_sec)


_last_cleanup = 0.0


def maybe_cleanup(interval: int = CLEANUP_INTERVAL_SEC, days: int = RETENTION_DAYS) -> int:
    global _last_cleanup
    now = time.time()
    if now - _last_cleanup < float(interval or 0):
        return 0
    _last_cleanup = now
    cutoff = _iso_before(days=days)
    try:
        from src.kernel.db_registry import cursor_for

        with cursor_for("insight", write=True) as c:
            c.execute("DELETE FROM grape_t_obs_webhook_rejects WHERE created_at != ''"
                      " AND created_at < ?", (cutoff,))
            n = int(c.rowcount or 0)
        if n:
            log.info(f"obs webhook rejects cleanup: removed {n} rows older than {days}d")
        return n
    except Exception as e:
        log.warning(f"obs webhook rejects cleanup failed: {e}")
        return 0


TABLE = "grape_t_obs_webhook_rejects"
TIME_INDEX = "idx_grape_t_obs_webhook_rejects_time_repo"
_MYSQL_INDEX_PREFIX = 191


def _migration_conn():
    from src.api import db_setup as ds
    from src.kernel.session_manager import db as _db

    return ds._migration_conn("insight", default=_db)


def ensure_table(conn: Any = None) -> bool:
    from src.api import db_setup as ds
    from src.domains.insight.schema_ddl import _OBS_WEBHOOK_REJECTS_DDL

    target = conn if conn is not None else _migration_conn()
    c = target.cursor()
    if ds._table_present(c, TABLE):
        return False
    c.execute(_OBS_WEBHOOK_REJECTS_DDL)
    target.commit()
    return True


def verify_table(conn: Any = None) -> None:
    from src.api import db_setup as ds

    target = conn if conn is not None else _migration_conn()
    if not ds._table_present(target.cursor(), TABLE):
        raise RuntimeError(f"202611240016 post_check 未收敛：{TABLE} 缺失（不盖章，下次启动重试）")
    log.info(f"202611240016 post_check 通过：{TABLE} 在位")


def ensure_time_index(conn: Any = None) -> bool:
    from src.api import db_setup as ds

    target = conn if conn is not None else _migration_conn()
    ensure_table(target)
    c = target.cursor()
    if ds._index_present(c, TABLE, TIME_INDEX):
        return False
    if ds._mysql_backend():
        ddl = (f"CREATE INDEX {TIME_INDEX} ON {TABLE}"
               f"(created_at({_MYSQL_INDEX_PREFIX}), repo_key({_MYSQL_INDEX_PREFIX}))")
    else:
        ddl = f"CREATE INDEX {TIME_INDEX} ON {TABLE}(created_at, repo_key)"
    try:
        c.execute(ddl)
    except Exception as e:
        if "1061" in str(e) or "already exists" in str(e).lower():
            log.info(f"{TIME_INDEX} 已存在（1061），视为建成")
        else:
            target.rollback()
            raise
    target.commit()
    return True


def verify_time_index(conn: Any = None) -> None:
    from src.api import db_setup as ds

    target = conn if conn is not None else _migration_conn()
    c = target.cursor()
    if not ds._table_present(c, TABLE):
        raise RuntimeError(f"202611250006 post_check 未收敛：{TABLE} 缺失（不盖章，下次启动重试）")
    if not ds._index_present(c, TABLE, TIME_INDEX):
        raise RuntimeError(
            f"202611250006 post_check 未收敛：{TIME_INDEX} 缺失（索引未建成，不盖章，下次启动重试）")


def aggregate_recent(since_iso: str, reasons: "tuple[str, ...] | list[str]") -> List[Dict[str, Any]]:
    from src.kernel.db_registry import cursor_for

    _reasons = tuple(reasons or ())
    if not _reasons:
        return []
    _ph = ",".join("?" for _ in _reasons)
    out: List[Dict[str, Any]] = []
    with cursor_for("insight") as c:
        c.execute(
            f"SELECT repo_key, provider, reason, MAX(created_at), COUNT(*) "
            f"FROM {TABLE} "
            f"WHERE created_at >= ? AND reason IN ({_ph}) "
            f"GROUP BY repo_key, provider, reason",
            (since_iso, *_reasons),
        )
        for row in c.fetchall() or []:
            out.append({"repo_key": str(row[0] or ""), "provider": str(row[1] or ""),
                        "reason": str(row[2] or ""), "last_at": str(row[3] or ""),
                        "count": int(row[4] or 0)})
    return out
