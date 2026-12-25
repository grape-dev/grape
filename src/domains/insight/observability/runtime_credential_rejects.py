
from __future__ import annotations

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
from src.domains.insight.observability.webhook_rejects import token_fingerprint

RETENTION_DAYS = 14
CLEANUP_INTERVAL_SEC = 3600

_DB_ENABLED, _SYNC_MODE = writer_mode("OBS_RUNTIME_CRED_REJECTS")

REASONS = ("bad_prefix", "not_found", "inactive")
MAX_PATH_LEN = 200
MAX_IP_LEN = 64
SAMPLE_WINDOW_SEC = 60
MAX_SAMPLE_KEYS = 4096

_INSERT_SQL = ("INSERT INTO grape_t_obs_runtime_credential_rejects "
               "(id, token_fp, ip, method, path, reason, credential_id, credential_status, created_at) "
               "VALUES (?,?,?,?,?,?,?,?,?)")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _iso_before(seconds: float = 0, days: float = 0) -> str:
    delta = timedelta(seconds=seconds, days=days)
    return (datetime.now(timezone.utc) - delta).isoformat(timespec="microseconds")


def dim_key(token_fp: str, ip: str) -> str:
    return f"cred:{token_fp or '-'}@ip:{ip or '-'}"


def clean_path(path: Any) -> str:
    p = str(path or "").split("?", 1)[0].split("#", 1)[0]
    return p[:MAX_PATH_LEN]


def clean_ip(ip: Any) -> str:
    return str(ip or "").strip()[:MAX_IP_LEN]


def _row(token_fp: str, ip: str, method: str, path: str, reason: str,
         credential_id: int, credential_status: str) -> tuple:
    return (token_fp or "", clean_ip(ip), (method or "").upper()[:16], clean_path(path),
            reason or "not_found", int(credential_id or 0), credential_status or "", _now_iso())


_ledger_sample_seen: Dict[str, float] = {}
_ledger_sample_lock = threading.Lock()
_log_sample_seen: Dict[str, float] = {}
_log_sample_lock = threading.Lock()


def _sample_accept(seen: Dict[str, float], lock: threading.Lock, token_fp: str, ip: str,
                   window_sec: float = SAMPLE_WINDOW_SEC) -> bool:
    now = time.time()
    key = dim_key(token_fp, clean_ip(ip))
    with lock:
        last = seen.get(key)
        if last is not None and now - last < float(window_sec):
            return False
        seen[key] = now
        if len(seen) > MAX_SAMPLE_KEYS:
            stale_cutoff = now - max(float(window_sec), 1.0) * 2
            for _k in [k for k, v in seen.items() if v < stale_cutoff]:
                seen.pop(_k, None)
            if len(seen) > MAX_SAMPLE_KEYS:
                for _k in list(seen)[:len(seen) - MAX_SAMPLE_KEYS]:
                    seen.pop(_k, None)
        return True


def accept_log_sample(token_fp: str, ip: str,
                      window_sec: float = SAMPLE_WINDOW_SEC) -> bool:
    return _sample_accept(_log_sample_seen, _log_sample_lock, token_fp, ip, window_sec)


def reset_sampling() -> None:
    with _ledger_sample_lock:
        _ledger_sample_seen.clear()
    with _log_sample_lock:
        _log_sample_seen.clear()


_WRITER = BoundedRowWriter(label="obs runtime credential rejects", insert_sql=_INSERT_SQL,
                          thread_name="obs-runtime-cred-reject-writer", uuid_id=True)


class _RejectRecorder(BoundedRowWriter):

    def __init__(self, maxsize: int = QUEUE_MAXSIZE) -> None:
        super().__init__(label="obs runtime credential rejects", insert_sql=_INSERT_SQL,
                         maxsize=maxsize, thread_name="obs-runtime-cred-reject-writer",
                         uuid_id=True)

    def record(self, token_fp: str, ip: str = "", method: str = "", path: str = "",
               reason: str = "not_found", credential_id: int = 0,
               credential_status: str = "") -> bool:
        return self.enqueue(_row(token_fp, ip, method, path, reason,
                                 credential_id, credential_status))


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


def record_reject(token: Any, ip: str = "", method: str = "", path: str = "",
                  reason: str = "not_found", credential_id: int = 0,
                  credential_status: str = "") -> bool:
    try:
        from src.domains.insight.observability import RUNTIME_CREDENTIAL_REJECTED_TOTAL
        RUNTIME_CREDENTIAL_REJECTED_TOTAL.labels(reason=reason or "not_found").inc()
    except Exception as e:
        log.debug(f"obs runtime credential reject counter unavailable: {e}")
    if not _DB_ENABLED:
        return False
    token_fp = token_fingerprint(token)
    if not _sample_accept(_ledger_sample_seen, _ledger_sample_lock, token_fp, ip):
        return False
    if _SYNC_MODE:
        return _WRITER.write_rows([_row(token_fp, ip, method, path, reason,
                                        credential_id, credential_status)])
    try:
        return _get_recorder().record(token_fp, ip, method, path, reason,
                                      credential_id, credential_status)
    except Exception as e:
        log.debug(f"obs runtime credential reject record failed: {e}")
        return False


def flush(timeout: float = 2.0) -> None:
    if _recorder is not None:
        _recorder.flush(timeout)


def stats() -> Dict[str, int]:
    return _recorder.stats() if _recorder is not None else {
        "queued": 0, "written": 0, "dropped": 0, "failed": 0}


def count_recent_split(cursor, window_sec: float = 600.0,
                       presence_sec: float = 1800.0) -> Dict[str, int]:
    window_cutoff = _iso_before(seconds=window_sec)
    presence_cutoff = _iso_before(seconds=presence_sec)
    cursor.execute("SELECT token_fp, ip,"
                   " SUM(CASE WHEN created_at >= ? THEN 1 ELSE 0 END)"
                   " FROM grape_t_obs_runtime_credential_rejects"
                   " WHERE created_at >= ? GROUP BY token_fp, ip",
                   (window_cutoff, presence_cutoff))
    out: Dict[str, int] = {}
    for row in cursor.fetchall() or []:
        out[dim_key(str(row[0] or ""), str(row[1] or ""))] = int(row[2] or 0)
    return out


def count_recent(cursor, window_sec: float = 600.0) -> Dict[str, int]:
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
            c.execute("DELETE FROM grape_t_obs_runtime_credential_rejects WHERE created_at != ''"
                      " AND created_at < ?", (cutoff,))
            n = int(c.rowcount or 0)
        if n:
            log.info(f"obs runtime credential rejects cleanup: removed {n} rows older than {days}d")
        return n
    except Exception as e:
        log.warning(f"obs runtime credential rejects cleanup failed: {e}")
        return 0


TABLE = "grape_t_obs_runtime_credential_rejects"
TIME_INDEX = "idx_grape_t_obs_runtime_credential_rejects_time_dim"
_MYSQL_INDEX_PREFIX = 191


def _migration_conn():
    from src.api import db_setup as ds
    from src.kernel.session_manager import db as _db

    return ds._migration_conn("insight", default=_db)


def ensure_table(conn: Any = None) -> bool:
    from src.api import db_setup as ds
    from src.domains.insight.schema_ddl import _OBS_RUNTIME_CREDENTIAL_REJECTS_DDL

    target = conn if conn is not None else _migration_conn()
    c = target.cursor()
    if ds._table_present(c, TABLE):
        return False
    c.execute(_OBS_RUNTIME_CREDENTIAL_REJECTS_DDL)
    target.commit()
    return True


def verify_table(conn: Any = None) -> None:
    from src.api import db_setup as ds

    target = conn if conn is not None else _migration_conn()
    if not ds._table_present(target.cursor(), TABLE):
        raise RuntimeError(f"202611260008 post_check 未收敛：{TABLE} 缺失（不盖章，下次启动重试）")
    log.info(f"202611260008 post_check 通过：{TABLE} 在位")


def ensure_time_index(conn: Any = None) -> bool:
    from src.api import db_setup as ds

    target = conn if conn is not None else _migration_conn()
    ensure_table(target)
    c = target.cursor()
    if ds._index_present(c, TABLE, TIME_INDEX):
        return False
    if ds._mysql_backend():
        ddl = (f"CREATE INDEX {TIME_INDEX} ON {TABLE}"
               f"(created_at({_MYSQL_INDEX_PREFIX}), token_fp({_MYSQL_INDEX_PREFIX}), ip({_MYSQL_INDEX_PREFIX}))")
    else:
        ddl = f"CREATE INDEX {TIME_INDEX} ON {TABLE}(created_at, token_fp, ip)"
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
        raise RuntimeError(f"202611260009 post_check 未收敛：{TABLE} 缺失（不盖章，下次启动重试）")
    if not ds._index_present(c, TABLE, TIME_INDEX):
        raise RuntimeError(
            f"202611260009 post_check 未收敛：{TIME_INDEX} 缺失（索引未建成，不盖章，下次启动重试）")
    log.info(f"202611260009 post_check 通过：{TIME_INDEX} 在位")
