from __future__ import annotations

import logging
import time

_log = logging.getLogger("devops-bot")

from src.kernel.audit.config import (
    AUDIT_LOCK_WAIT_SECONDS,
    AUDIT_RETRY_BACKOFF_BASE_SECONDS,
    AUDIT_RETRY_BACKOFF_MAX_SECONDS,
    WRITE_RETRIES,
)

AUDIT_WRITE_RETRIES = WRITE_RETRIES
AUDIT_LOCK_NAME = "grape_audit:mgmt"


def audit_dialect(conn=None) -> str:
    if conn is not None:
        try:
            from src.kernel.db_health import is_sqlite_conn
            if is_sqlite_conn(conn):
                return "sqlite"
        except Exception:
            pass
        mod = type(conn).__module__.lower()
        name = type(conn).__name__.lower()
        if "sqlite" in mod or "sqlite" in name:
            return "sqlite"
        if "mysql" in mod or "mysql" in name or "pymysql" in mod:
            return "mysql"
    try:
        from src.kernel.mysql_compat import get_db_backend
        return "mysql" if str(get_db_backend() or "").lower() == "mysql" else "sqlite"
    except Exception:
        return "sqlite"


def acquire_audit_serial(conn, dialect: str | None = None) -> str:
    _d = str(dialect or audit_dialect(conn) or "sqlite").lower()
    cur = conn.cursor()
    try:
        if _d == "mysql":
            wait = float(AUDIT_LOCK_WAIT_SECONDS)
            cur.execute(
                f"SELECT GET_LOCK('{AUDIT_LOCK_NAME}', {wait})")
            row = cur.fetchone()
            if not row or int(row[0] or 0) != 1:
                raise RuntimeError(f"audit lock timeout: {AUDIT_LOCK_NAME}")
            return "mysql"
        try:
            cur.execute("BEGIN IMMEDIATE")
        except Exception as exc:
            if "within a transaction" not in str(exc).lower():
                raise
        return "sqlite"
    finally:
        cur.close()


def release_audit_serial(conn, dialect: str | None = None) -> bool:
    if str(dialect or "").lower() != "mysql":
        return True
    try:
        cur = conn.cursor()
        try:
            cur.execute(f"SELECT RELEASE_LOCK('{AUDIT_LOCK_NAME}')")
            cur.fetchone()
        finally:
            cur.close()
        return True
    except Exception as exc:
        _log.warning(f"audit serial release failed ({AUDIT_LOCK_NAME}): "
                     f"{type(exc).__name__}: {exc}")
        _inc_audit_error("release_serial")
        try:
            conn.rollback()
        except Exception:
            pass
        return False


def _inc_audit_error(phase: str) -> None:
    try:
        from src.kernel.audit.metrics import inc as _inc
        _inc("errors", {"phase": phase})
    except Exception:
        pass


def retry_backoff_seconds(attempt: int) -> float:
    if AUDIT_RETRY_BACKOFF_BASE_SECONDS is None:
        return 0.0
    delay = AUDIT_RETRY_BACKOFF_BASE_SECONDS * (int(attempt) + 1)
    if AUDIT_RETRY_BACKOFF_MAX_SECONDS is not None:
        delay = min(delay, AUDIT_RETRY_BACKOFF_MAX_SECONDS)
    return delay


def sleep_audit_retry(attempt: int) -> None:
    time.sleep(retry_backoff_seconds(attempt))
