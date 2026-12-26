from __future__ import annotations

import os
import threading
import time

_LOCK = threading.Lock()
_SCHEMA_EPOCH_META_KEY = "schema_epoch"
_COLUMN_CACHE: dict[tuple, bool] = {}


class _ColumnProbeFlight:
    __slots__ = ("done",)

    def __init__(self) -> None:
        self.done = threading.Event()


_COLUMN_INFLIGHT: dict[tuple, _ColumnProbeFlight] = {}
_DDL_GENERATION = 0


def _is_mysql() -> bool:
    try:
        from src.kernel.session_manager import _is_mysql_backend
        return bool(_is_mysql_backend())
    except Exception:
        return False


def _connection_scope(cursor) -> tuple:
    ident = getattr(cursor, "connection_identity", None)
    if callable(ident):
        try:
            return ("ident", ident())
        except Exception:
            pass
    scope = getattr(cursor, "cache_scope", None)
    if scope is not None:
        try:
            return ("scope", scope)
        except Exception:
            pass
    try:
        from src.kernel import db_registry
        generation = db_registry.pool_generation("runtime")
    except Exception:
        generation = 0
    if _is_mysql():
        try:
            import hashlib
            from src.kernel import db_registry
            dsn = ""
            try:
                dsn = db_registry.dsn_of("runtime") or ""
            except Exception:
                dsn = ""
            if not dsn:
                dsn = "|".join((
                    os.environ.get("DEVOPS_DB_HOST", ""),
                    os.environ.get("DEVOPS_DB_PORT", ""),
                    os.environ.get("DEVOPS_DB_NAME", ""),
                ))
            digest = hashlib.sha1(dsn.encode("utf-8")).hexdigest()[:16] if dsn else ""
            return ("mysql", digest, generation)
        except Exception:
            return ("mysql", "", generation)
    try:
        from src.domains.runtime.db_read import _reader_db_path
        path = _reader_db_path()
    except Exception:
        try:
            from src.kernel.session_manager import default_db_path
            path = os.path.abspath(os.environ.get("DEVOPS_DB_PATH", default_db_path()))
        except Exception:
            path = os.environ.get("DEVOPS_DB_PATH", "")
    return ("sqlite", path, generation)


def _db_schema_epoch(cursor) -> str | None:
    try:
        if _is_mysql():
            cursor.execute(
                "SELECT value FROM meta WHERE key=? LIMIT 1",
                (_SCHEMA_EPOCH_META_KEY,))
            row = cursor.fetchone()
            return str(row[0] or "") if row else ""
        row = cursor.execute("PRAGMA schema_version").fetchone()
        return str(row[0]) if row else ""
    except Exception:
        return None


def bump_schema_epoch(target, reason: str = "") -> None:
    if not _is_mysql():
        return
    try:
        cursor = target.cursor() if hasattr(target, "cursor") else target
        token = f"{time.time_ns()}-{os.getpid()}"
        cursor.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES (?,?)",
            (_SCHEMA_EPOCH_META_KEY, token))
        if hasattr(target, "commit"):
            target.commit()
    except Exception as _e:
        try:
            from src.kernel.config import log
            log.warning(f"schema_probe: bump schema epoch failed ({reason}): {_e}")
        except Exception:
            pass


def schema_cache_generation() -> int:
    with _LOCK:
        return _DDL_GENERATION


def invalidate_schema_cache(reason: str = "") -> int:
    global _DDL_GENERATION
    with _LOCK:
        _DDL_GENERATION += 1
        _COLUMN_CACHE.clear()
        _flights = list(_COLUMN_INFLIGHT.values())
        for _flight in _flights:
            _flight.done.set()
        _COLUMN_INFLIGHT.clear()
        return _DDL_GENERATION


def clear_schema_cache() -> None:
    with _LOCK:
        _COLUMN_CACHE.clear()


def _probe_column_exists(cursor, table: str, column: str) -> bool | None:
    try:
        if _is_mysql():
            cursor.execute(
                "SELECT 1 FROM information_schema.columns "
                "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=? AND COLUMN_NAME=? LIMIT 1",
                (table, column))
            return cursor.fetchone() is not None
        rows = cursor.execute(f"PRAGMA table_info({table})").fetchall()
        return column in [r[1] for r in rows]
    except Exception:
        return None


def column_exists(cursor, table: str, column: str) -> bool:
    if not table or not column:
        return False
    try:
        scope = _connection_scope(cursor)
    except Exception:
        scope = None
    db_epoch = _db_schema_epoch(cursor)
    if scope is None or db_epoch is None:
        return bool(_probe_column_exists(cursor, table, column))
    while True:
        with _LOCK:
            generation = _DDL_GENERATION
            key = (scope, generation, db_epoch, str(table), str(column))
            if key in _COLUMN_CACHE:
                return _COLUMN_CACHE[key]
            _flight = _COLUMN_INFLIGHT.get(key)
            if _flight is None:
                _flight = _ColumnProbeFlight()
                _COLUMN_INFLIGHT[key] = _flight
                break
        _flight.done.wait()
    value = None
    try:
        value = _probe_column_exists(cursor, table, column)
    finally:
        with _LOCK:
            if _COLUMN_INFLIGHT.get(key) is _flight:
                _COLUMN_INFLIGHT.pop(key, None)
                if value is not None:
                    _COLUMN_CACHE[key] = bool(value)
            _flight.done.set()
    return bool(value)



def available_columns(cursor, table: str, columns) -> list[str]:
    seen = set()
    out = []
    for column in columns or ():
        name = str(column or "").strip()
        if not name or name in seen:
            continue
        seen.add(name)
        if column_exists(cursor, table, name):
            out.append(name)
    return out

def relation_kind(cursor, table: str) -> str | None:
    if not table:
        return None
    try:
        if _is_mysql():
            cursor.execute(
                "SELECT TABLE_TYPE FROM information_schema.tables "
                "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=? LIMIT 1", (table,))
            row = cursor.fetchone()
            if not row:
                return None
            _type = str(row[0] or "").upper()
            if _type == "VIEW":
                return "view"
            return "table" if _type == "BASE TABLE" else None
        row = cursor.execute(
            "SELECT type FROM sqlite_master WHERE name=? AND type IN ('table','view') "
            "LIMIT 1", (table,)).fetchone()
        if not row:
            return None
        return "view" if str(row[0]).lower() == "view" else "table"
    except Exception:
        return None


def distributed_locks_present() -> bool | None:
    try:
        from src.kernel.owner_db import db_pair
        db, lock = db_pair("runtime")
        with lock:
            return relation_kind(db.cursor(), "distributed_locks") is not None
    except Exception:
        return None
