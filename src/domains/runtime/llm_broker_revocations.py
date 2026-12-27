
from __future__ import annotations

import os
import threading

from src.kernel import db_registry
from src.kernel.config import log

TABLE = "grape_t_llm_broker_revocations"
_ROW_ID = "llm-broker-revocations"

MIGRATION_VERSION = "202612160012"

DDL = (
    "CREATE TABLE IF NOT EXISTS " + TABLE + " ("
    "id TEXT PRIMARY KEY, "
    "task_id TEXT NOT NULL, "
    "revoked_at TEXT NOT NULL DEFAULT (datetime('now'))"
    ")"
)

_lock = threading.Lock()


def _pair():
    from src.kernel.owner_db import db_pair
    return db_pair("runtime")


def ensure_table(conn=None) -> bool:
    if conn is not None:
        c = conn.cursor()
        c.execute(DDL)
        conn.commit()
        return True
    conn, lock = _pair()
    with lock:
        c = conn.cursor()
        c.execute(DDL)
        conn.commit()
    return True


def verify_table(conn=None) -> None:
    if conn is not None:
        _check_table(conn.cursor())
        return
    conn, lock = _pair()
    with lock:
        _check_table(conn.cursor())


def ensure_table_migration() -> bool:
    from src.api import db_setup as ds
    from src.kernel.session_manager import db, db_lock

    conn = ds._migration_conn("runtime", default=db)
    from src.kernel.owner_db import owner_lock
    with (db_lock if conn is db else owner_lock("runtime")):
        c = conn.cursor()
        c.execute(DDL)
        conn.commit()
    return True


def verify_table_migration() -> None:
    from src.api import db_setup as ds
    from src.kernel.session_manager import db, db_lock

    conn = ds._migration_conn("runtime", default=db)
    from src.kernel.owner_db import owner_lock
    with (db_lock if conn is db else owner_lock("runtime")):
        _check_table(conn.cursor())


def _check_table(c) -> None:
    c.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (TABLE,))
    if not c.fetchone():
        raise RuntimeError(f"{MIGRATION_VERSION} post_check 未收敛："
                           f"{TABLE} 缺表（不盖章，下次启动重试）")


def revoke_task(task_id: str) -> None:
    if not task_id:
        raise ValueError("revoke requires task_id")
    import time as _time
    _utc_now = _time.strftime("%Y-%m-%d %H:%M:%S", _time.gmtime())
    conn, lock = _pair()
    with lock:
        c = conn.cursor()
        c.execute(
            f"REPLACE INTO {TABLE} (id, task_id, revoked_at) "
            f"VALUES (?, ?, ?)",
            (_ROW_ID + ":" + task_id, task_id, _utc_now))
        conn.commit()
    log.info(f"llm-broker revocation recorded task={task_id}")
    try:
        from src.domains.insight.observability.broker_ctrl_audit import safe_record
        safe_record(task_id=task_id, result="revoked_write", node_id="server",
                    ticket_fp="", key_fp="", remote_ip="", http_status=0)
    except Exception as _ae:
        log.warning(f"llm-broker revocation audit write failed: {_ae}")


def is_revoked(task_id: str) -> bool:
    if not task_id:
        return False
    try:
        conn, lock = _pair()
        with lock:
            c = conn.cursor()
            c.execute(f"SELECT 1 FROM {TABLE} WHERE id=? LIMIT 1",
                      (_ROW_ID + ":" + task_id,))
            return bool(c.fetchone())
    except Exception as e:
        raise RuntimeError(f"revocation lookup failed: {e}")


def clear_task(task_id: str) -> None:
    if not task_id:
        return
    conn, lock = _pair()
    with lock:
        c = conn.cursor()
        c.execute(f"DELETE FROM {TABLE} WHERE id=?", (_ROW_ID + ":" + task_id,))
        conn.commit()


KEEP_DAYS = int(os.environ.get("GRAPE_LLM_BROKER_REVOCATIONS_KEEP_DAYS", "7") or 7)


def purge_old_rows(keep_days: int = KEEP_DAYS, batch: int = 5000) -> int:
    import time as _time
    conn, lock = _pair()
    cut = _time.strftime("%Y-%m-%d %H:%M:%S",
                         _time.gmtime(_time.time() - keep_days * 86400))
    deleted = 0
    while True:
        with lock:
            c = conn.cursor()
            c.execute(
                f"SELECT id FROM {TABLE} WHERE revoked_at != '' "
                f"AND revoked_at < ? ORDER BY revoked_at, id LIMIT ?",
                (cut, int(batch)))
            rows = c.fetchall()
            if rows:
                c.executemany(f"DELETE FROM {TABLE} WHERE id = ?", [(r[0],) for r in rows])
                conn.commit()
        if not rows:
            break
        deleted += len(rows)
    if deleted:
        log.info(f"llm-broker revocations purged rows={deleted} keep_days={keep_days}")
    return deleted


MIGRATION = {
    "version": MIGRATION_VERSION,
    "name": "llm-broker-revocations-table",
    "kind": "safe",
    "domains": ("runtime",),
    "fn": ensure_table_migration,
    "post_check": verify_table_migration,
}

