"""Schema probes with a process-level column-existence cache.

``column_exists`` is called on hot read paths (QA/PR ledger queries, event detail,
pipeline reads). Without caching each request re-runs ``information_schema`` /
``PRAGMA table_info`` SQL even though schema changes only on migrations/DDL.

Cache keys carry the connection scope, process DDL generation and the DB-side schema
epoch, so a migration or rollback committed by another process drops the cache without
restarting readers. SQLite reads ``PRAGMA schema_version``; MySQL reads the shared
``meta.schema_epoch`` token bumped by ``bump_schema_epoch`` at DDL entrypoints.

Local invalidation triggers (all call ``invalidate_schema_cache``):

* ``src/api/db_setup.py::_ensure_column`` — any idempotent ADD COLUMN;
* ``src/api/db_setup.py::_run_migrations_with_conn`` — after every registered migration;
* ``src/api/db_setup.py::_run_all_migrations`` — end of the frozen legacy track;
* runtime migration functions that execute DDL directly (e.g.
  ``src/domains/runtime/migrations/events_pr_number_column.py``);
* tests/ops issuing raw ALTER statements call ``invalidate_schema_cache`` explicitly.

A failed probe is never cached: a transient DB error must retry on the next call.
"""
from __future__ import annotations

import os
import threading
import time

_LOCK = threading.Lock()
_SCHEMA_EPOCH_META_KEY = "schema_epoch"
#: (connection_scope, generation, db_epoch, table, column) -> bool
_COLUMN_CACHE: dict[tuple, bool] = {}


class _ColumnProbeFlight:
    __slots__ = ("done",)

    def __init__(self) -> None:
        self.done = threading.Event()


#: In-flight probe single-flight events keyed like _COLUMN_CACHE.
_COLUMN_INFLIGHT: dict[tuple, _ColumnProbeFlight] = {}
#: Process-level DDL generation; bumped on every invalidation.
_DDL_GENERATION = 0


def _is_mysql() -> bool:
    try:
        from src.kernel.session_manager import _is_mysql_backend
        return bool(_is_mysql_backend())
    except Exception:
        return False


def _connection_scope(cursor) -> tuple:
    """Process-level scope for the connection behind ``cursor``.

    Thread-local SQLite connections differ per request thread, so using cursor or
    connection object identity would collapse the process cache and re-probe every
    time. Use the resolved SQLite path, or the datastore name/DSN hash for MySQL,
    plus the domain pool generation (bumped on reconnect/DSN switch).

    A cursor may expose ``cache_scope``/``connection_identity`` (tests and domain
    proxies); otherwise fall back to the environment-derived store identity.
    """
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
        # No credentials in the key/logs: hash the DSN only for in-memory identity.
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
    """DB-side schema generation; changes when another process commits DDL."""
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
    """Bump the DB-side schema epoch so other processes drop cached column probes.

    SQLite tracks cross-connection DDL through ``PRAGMA schema_version``; MySQL has no
    equivalent schema cookie, so the shared ``meta.schema_epoch`` row carries the
    epoch. ``target`` may be a connection (committed here) or a cursor whose caller
    commits the surrounding DDL transaction.
    """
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
    except Exception as _e:  # noqa: BLE001 - readers fall back to local epoch
        try:
            from src.kernel.config import log
            log.warning(f"schema_probe: bump schema epoch failed ({reason}): {_e}")
        except Exception:
            pass


def schema_cache_generation() -> int:
    """Current DDL generation (bumped by every invalidation)."""
    with _LOCK:
        return _DDL_GENERATION


def invalidate_schema_cache(reason: str = "") -> int:
    """Drop all cached column probes and bump the DDL generation.

    Called by schema-changing code paths; safe to call unconditionally (no-op for
    readers, they simply re-probe on the next call).
    """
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
    """Clear entries without bumping the generation (test helper)."""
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
    """Return the requested columns that exist on ``table``, preserving order."""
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
    """runtime 库是否有 ``distributed_locks``（Issue #6380）。

    启动自检与健康检查共用：表归 runtime 域，连接走 ``db_pair("runtime")``，
    与建表迁移（202612250003）同源。``True``/``False`` 为明确在场/缺失，
    ``None`` 为探测不可用（域不可路由/连接异常）——调用方按「未知」处理，
    不据此误报缺失。
    """
    try:
        from src.kernel.owner_db import db_pair
        db, lock = db_pair("runtime")
        with lock:
            return relation_kind(db.cursor(), "distributed_locks") is not None
    except Exception:
        return None
