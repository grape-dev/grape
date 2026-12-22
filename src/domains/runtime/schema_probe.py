"""Schema probes with a process-level column-existence cache.

``column_exists`` is called on hot read paths (QA/PR ledger queries, event detail,
pipeline reads). Without caching each request re-runs ``information_schema`` /
``PRAGMA table_info`` SQL even though schema changes only on migrations/DDL.

Cache keys carry the process-level connection identity plus a monotonically
increasing DDL generation. Invalidation triggers (all call ``invalidate_schema_cache``):

* ``src/api/db_setup.py::_ensure_column`` — any idempotent ADD COLUMN;
* ``src/api/db_setup.py::_run_migrations_with_conn`` — before/after every registered
  migration function (covers direct ALTER/CREATE INDEX migrations);
* ``src/api/db_setup.py::_run_all_migrations`` — end of the frozen legacy track;
* runtime migration functions that execute DDL directly (e.g.
  ``src/domains/runtime/migrations/events_pr_number_column.py``);
* tests/ops issuing raw ALTER statements call ``invalidate_schema_cache`` explicitly.

A failed probe is never cached: a transient DB error must retry on the next call.
"""
from __future__ import annotations

import os
import threading

_LOCK = threading.Lock()
#: (connection_scope, generation, table, column) -> bool
_COLUMN_CACHE: dict[tuple, bool] = {}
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
        return _DDL_GENERATION


def clear_schema_cache() -> None:
    """Clear entries without bumping the generation (test helper)."""
    with _LOCK:
        _COLUMN_CACHE.clear()


def column_exists(cursor, table: str, column: str) -> bool:
    if not table or not column:
        return False
    try:
        scope = _connection_scope(cursor)
    except Exception:
        scope = None
    generation = schema_cache_generation()
    key = (scope, generation, str(table), str(column))
    if scope is not None:
        with _LOCK:
            if key in _COLUMN_CACHE:
                return _COLUMN_CACHE[key]
    try:
        if _is_mysql():
            cursor.execute(
                "SELECT 1 FROM information_schema.columns "
                "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=? AND COLUMN_NAME=? LIMIT 1",
                (table, column))
            value = cursor.fetchone() is not None
        else:
            rows = cursor.execute(f"PRAGMA table_info({table})").fetchall()
            value = column in [r[1] for r in rows]
    except Exception:
        # Probe failure is not cached: the next call must retry.
        return False
    if scope is not None:
        with _LOCK:
            _COLUMN_CACHE[key] = bool(value)
    return bool(value)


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
