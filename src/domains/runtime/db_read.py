from __future__ import annotations

import contextlib
import logging
import os
import threading

log = logging.getLogger(__name__)

_reader_local = threading.local()


def _close_quietly(cursor_or_conn) -> None:
    try:
        cursor_or_conn.close()
    except Exception as _e:
        log.debug(f"db_read: close failed: {_e}")


def _reader_db_path() -> str:
    from src.kernel.session_manager import default_db_path
    return os.path.abspath(os.environ.get("DEVOPS_DB_PATH", default_db_path()))


def _thread_reader_conn():
    from src.kernel import session_manager as _sm
    from src.kernel.db_health import SelfHealingSQLiteDB

    path = _reader_db_path()
    cached = getattr(_reader_local, "conn", None)
    if cached is not None and getattr(_reader_local, "path", None) == path:
        return cached
    if cached is not None:
        _close_quietly(cached)
    conn = SelfHealingSQLiteDB(lambda: _sm._build_sqlite_db(path), path)
    conn.execute("SELECT 1").fetchone()
    _reader_local.conn = conn
    _reader_local.path = path
    return conn


def _own_dsn_runtime() -> bool:
    from src.kernel import db_registry as _dbreg
    try:
        return _dbreg.route_of("runtime") == "domain"
    except _dbreg.DomainUnavailable:
        raise
    except Exception as _e:
        log.debug(f"route_of('runtime') probe failed: {_e}")
        return False


@contextlib.contextmanager
def runtime_read(proxy):
    """接一个 ``_DomainDbProxy``，产出只读游标。

    自有 DSN：独立连接、零锁（连接用完即关，归还线程本地池）；
    单库 SQLite / MySQL：线程内复用独立只读连接，同样不取进程级 db_lock。
    """
    from src.domains.runtime.search_policy import guard_search_cursor

    if _own_dsn_runtime():
        c = proxy.cursor()
        try:
            with guard_search_cursor(c):
                yield c
        finally:
            _close_quietly(c)
        return
    from src.domains.runtime.search_policy import mysql_backend
    if not mysql_backend():
        # SQLite：每线程独立连接，WAL 读者与写者并发，无需进程级 db_lock。
        c = _thread_reader_conn().cursor()
        try:
            with guard_search_cursor(c):
                yield c
        finally:
            _close_quietly(c)
        return
    c = proxy.cursor()
    try:
        with guard_search_cursor(c):
            yield c
    finally:
        _close_quietly(c)


def runtime_read_cursor():
    from src.kernel import db_registry
    if db_registry.db_lock_held():
        return db_registry.cursor_for("runtime")
    return db_registry.read_cursor_for("runtime")
