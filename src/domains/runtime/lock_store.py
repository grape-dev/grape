from __future__ import annotations

import contextlib
import os
import sqlite3
import tempfile
import threading

LOCK_STORE_PATH_ENV = "GRAPE_BRANCH_GUARD_LOCK_DB"

_state_lock = threading.Lock()
_degraded = False
_degraded_path = ""
_degraded_reason = ""
_degraded_exception_type = ""


def is_readonly_error(exc: BaseException | None) -> bool:
    if exc is None:
        return False
    code = getattr(exc, "sqlite_errorcode", None)
    if isinstance(code, int) and (code & 0xFF) == 8:
        return True
    text = str(exc).lower()
    markers = (
        "attempt to write a readonly database",
        "attempt to write a read-only database",
        "readonly database",
        "read-only database",
        "sqlite_readonly",
        "cannot execute statement in a read only transaction",
        "mysql server is running with the --read-only option",
    )
    return any(marker in text for marker in markers)


def _native_temp_root() -> str:
    explicit = (os.environ.get("TASK_TMPDIR") or "").strip()
    for cand in (explicit, os.environ.get("TMPDIR"), os.environ.get("TEMP"),
                 os.environ.get("TMP")):
        cand = (cand or "").strip()
        if cand and os.path.isdir(cand):
            return cand
    return tempfile.gettempdir()


def fallback_path() -> str:
    explicit = (os.environ.get(LOCK_STORE_PATH_ENV) or "").strip()
    if explicit:
        return os.path.abspath(explicit)
    base = _native_temp_root().strip()
    uid = os.getuid() if hasattr(os, "getuid") else 0
    return os.path.join(base, "grape-branch-guard", f"locks-{uid}.db")


def mark_degraded(reason: str = "", exception_type: str = "") -> None:
    global _degraded, _degraded_path, _degraded_reason, _degraded_exception_type
    with _state_lock:
        _degraded = True
        _degraded_path = fallback_path()
        _degraded_reason = str(reason or "")[:500]
        _degraded_exception_type = str(exception_type or "")


def is_degraded() -> bool:
    return bool(_degraded)


def degraded_state() -> dict:
    return {
        "degraded": _degraded,
        "path": _degraded_path,
        "reason": _degraded_reason,
        "exception_type": _degraded_exception_type,
    }


def reset_degraded_state() -> None:
    global _degraded, _degraded_path, _degraded_reason, _degraded_exception_type
    with _state_lock:
        _degraded = False
        _degraded_path = ""
        _degraded_reason = ""
        _degraded_exception_type = ""


def _ensure_tables(conn: sqlite3.Connection) -> None:
    from src.domains.runtime.schema_ddl import (
        BRANCH_GUARD_STATE_DDL, DISTRIBUTED_LOCKS_DDL)
    conn.execute(DISTRIBUTED_LOCKS_DDL)
    conn.execute(BRANCH_GUARD_STATE_DDL)
    conn.commit()


@contextlib.contextmanager
def fallback_tx():
    path = fallback_path()
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(path, check_same_thread=False, timeout=5)
    try:
        with contextlib.suppress(Exception):
            conn.execute("PRAGMA busy_timeout=5000")
        with contextlib.suppress(Exception):
            conn.execute("PRAGMA journal_mode=WAL")
        _ensure_tables(conn)
        cur = conn.cursor()
        try:
            yield cur
            conn.commit()
        except Exception:
            with contextlib.suppress(Exception):
                conn.rollback()
            raise
    finally:
        conn.close()
