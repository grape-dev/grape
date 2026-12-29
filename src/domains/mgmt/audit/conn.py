"""Dedicated MySQL connection for audit writes.

Audit queue drains can spend seconds inserting rows into the large
``audit_logs`` table.  They must not share the process-global ``mgmt``
``db_lock`` / connection with user-facing requests, otherwise every slow
audit insert stalls ``/metrics`` scrapes and user API calls.
"""
from __future__ import annotations

import threading
from typing import Any

from src.kernel.config import log


def _is_conn_error(exc: BaseException) -> bool:
    if isinstance(exc, (ConnectionError, BrokenPipeError, ConnectionResetError,
                        ConnectionRefusedError)):
        return True
    args = getattr(exc, "args", ()) or ()
    if args and isinstance(args[0], int) and args[0] in (0, 2006, 2013, 2014, 2045, 2055):
        return True
    return type(exc).__name__ == "InterfaceError"


class _DedicatedCursor:

    def __init__(self, owner: "DedicatedAuditConn"):
        self._owner = owner
        self._cur = None

    def _cursor(self):
        if self._cur is None:
            self._cur = self._owner._ensure().cursor()
        return self._cur

    def _execute(self, sql: str, params=None):
        try:
            cur = self._cursor()
            return cur.execute(sql) if params is None else cur.execute(sql, params)
        except Exception as exc:
            if not _is_conn_error(exc):
                raise
            self._cur = None
            self._owner._drop()
            cur = self._cursor()
            return cur.execute(sql) if params is None else cur.execute(sql, params)

    def execute(self, sql: str, params=None):
        return self._execute(sql, params)

    def executemany(self, sql: str, seq):
        try:
            return self._cursor().executemany(sql, seq)
        except Exception as exc:
            if not _is_conn_error(exc):
                raise
            self._cur = None
            self._owner._drop()
            return self._cursor().executemany(sql, seq)

    def fetchone(self):
        return self._cursor().fetchone()

    def fetchall(self):
        return self._cursor().fetchall()

    def fetchmany(self, *a, **kw):
        return self._cursor().fetchmany(*a, **kw)

    def close(self):
        cur, self._cur = self._cur, None
        if cur is not None:
            try:
                cur.close()
            except Exception:
                pass

    def __getattr__(self, item: str) -> Any:
        return getattr(self._cursor(), item)


class DedicatedAuditConn:
    """Single non-pooled connection owned by the audit store."""

    def __init__(self, domain: str = "mgmt"):
        self._domain = domain
        self._guard = threading.RLock()
        self._conn = None
        self._ensure()

    def _ensure(self):
        with self._guard:
            if self._conn is None:
                from src.kernel import db_registry
                self._conn = db_registry.new_connection(
                    self._domain, autocommit=False, pooled=False)
            return self._conn

    def _drop(self) -> None:
        with self._guard:
            conn, self._conn = self._conn, None
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    def _safe_call(self, name: str, *args, **kwargs):
        try:
            return getattr(self._ensure(), name)(*args, **kwargs)
        except Exception as exc:
            if _is_conn_error(exc):
                self._drop()
            raise

    def cursor(self, *args, **kwargs):
        if args or kwargs:
            return self._ensure().cursor(*args, **kwargs)
        return _DedicatedCursor(self)

    def commit(self):
        return self._safe_call("commit")

    def rollback(self):
        return self._safe_call("rollback")

    def close(self):
        self._drop()

    def __getattr__(self, item: str) -> Any:
        return getattr(self._ensure(), item)