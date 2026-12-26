from __future__ import annotations

import threading
from typing import Any

from src.kernel.db_health import is_sqlite_conn
from src.kernel.db_lock_metrics import TrackedRLock

_VALID = ("mgmt", "runtime", "insight")

_locks: dict[str, "TrackedRLock"] = {}
_locks_guard = threading.Lock()


def _resolve_conn(domain: str) -> Any:
    from src.kernel import db_registry
    try:
        conn = db_registry.domain_db(domain)
    except Exception:
        conn = None
    if conn is not None:
        return conn
    from src.kernel.session_manager import db as _process_db
    return _process_db


class _OwnerDB:

    __slots__ = ("domain",)

    def __init__(self, domain: str):
        self.domain = domain

    def _conn(self) -> Any:
        return _resolve_conn(self.domain)

    def connection_identity(self) -> tuple[int, bool]:
        from src.kernel import db_registry
        from src.kernel.session_manager import db as _process_db
        return db_registry.pool_generation(self.domain), self._conn() is _process_db

    def cursor(self, *args, **kwargs):
        return _RetryCursor(self)

    def execute(self, sql: str, params=None):
        c = _RetryCursor(self)
        c.execute(sql, params)
        return c

    def commit(self):
        return self._conn().commit()

    def rollback(self):
        try:
            return self._conn().rollback()
        except Exception:
            return None

    def __getattr__(self, item):
        return getattr(self._conn(), item)

    def __repr__(self) -> str:
        return f"<owner_db {self.domain}>"


@is_sqlite_conn.register(_OwnerDB)
def _is_owner_sqlite(conn: _OwnerDB) -> bool:
    return is_sqlite_conn(conn._conn())


def _is_disconnect(exc: BaseException) -> bool:
    try:
        import pymysql
    except Exception:
        pymysql = None
    if pymysql is not None:
        if isinstance(exc, (pymysql.err.InterfaceError, pymysql.err.OperationalError)):
            code = exc.args[0] if exc.args else None
            if code in (0, 2006, 2013, 2014):
                return True
        if isinstance(exc, pymysql.err.InterfaceError):
            return True
    name = type(exc).__name__
    return name in ("InterfaceError", "ConnectionError", "ConnectionRefusedError",
                    "ConnectionResetError", "BrokenPipeError")


class _RetryCursor:

    __slots__ = ("_proxy", "_cur")

    def __init__(self, proxy: "_OwnerDB"):
        self._proxy = proxy
        self._cur = None

    def _cursor(self):
        if self._cur is None:
            self._cur = self._proxy._conn().cursor()
        return self._cur

    def _reopen(self):
        from src.kernel import db_registry
        db_registry.reset_domain(self._proxy.domain)
        self._cur = None

    def execute(self, sql: str, params=None):
        try:
            c = self._cursor()
            return c.execute(sql) if params is None else c.execute(sql, params)
        except Exception as exc:
            if not _is_disconnect(exc):
                raise
            self._reopen()
            c = self._cursor()
            return c.execute(sql) if params is None else c.execute(sql, params)

    def executemany(self, sql: str, seq):
        try:
            return self._cursor().executemany(sql, seq)
        except Exception as exc:
            if not _is_disconnect(exc):
                raise
            self._reopen()
            return self._cursor().executemany(sql, seq)

    def __getattr__(self, item):
        return getattr(self._cursor(), item)


class OwnerDomainUnavailable(RuntimeError):
    pass


def owner_available(domain: str) -> bool:
    from src.kernel import db_registry
    route = db_registry.domain_route(domain)
    if route == "unavailable":
        return False
    if route == "owner":
        try:
            return db_registry.domain_db(domain) is not None
        except Exception:
            return False
    return True


def require_owner(domain: str) -> _OwnerDB:
    if not owner_available(domain):
        raise OwnerDomainUnavailable(
            f"domain '{domain}' owner DB unavailable: missing GRAPE_DSN_{domain.upper()} "
            f"(or GRAPE_{domain.upper()}_DB_NAME != DEVOPS_DB_NAME / connection failed); "
            f"refusing silent fallback to the process DB")
    return owner_db(domain)


def db_pair_strict(domain: str) -> tuple[_OwnerDB, "TrackedRLock"]:
    return require_owner(domain), owner_lock(domain)


_proxies: dict[str, _OwnerDB] = {}


def owner_db(domain: str) -> _OwnerDB:
    dom = (domain or "").strip().lower()
    if dom not in _VALID:
        raise ValueError(f"unknown domain: {domain}")
    if dom not in _proxies:
        _proxies[dom] = _OwnerDB(dom)
    return _proxies[dom]


def owner_lock(domain: str) -> "TrackedRLock":
    dom = (domain or "").strip().lower()
    if dom not in _VALID:
        raise ValueError(f"unknown domain: {domain}")
    with _locks_guard:
        if dom not in _locks:
            _locks[dom] = TrackedRLock(name=f"domain:{dom}")
        return _locks[dom]


def _resolves_to_process_db(domain: str) -> bool:
    from src.kernel.session_manager import db as _process_db
    return _resolve_conn(domain) is _process_db


def db_pair(domain: str) -> tuple[_OwnerDB, "TrackedRLock"]:
    db = owner_db(domain)
    if _resolves_to_process_db(domain):
        from src.kernel.session_manager import db_lock
        return db, db_lock
    return db, owner_lock(domain)


__all__ = ["owner_db", "owner_lock", "db_pair", "require_owner", "db_pair_strict",
           "owner_available", "OwnerDomainUnavailable"]