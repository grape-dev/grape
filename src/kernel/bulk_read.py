from __future__ import annotations

from contextlib import contextmanager
from typing import Iterator

SQL_IN_TERMS = 200


@contextmanager
def reader(domain: str = "") -> Iterator:
    from src.kernel.session_manager import _is_mysql_backend
    if _is_mysql_backend():
        if domain:
            try:
                from src.kernel import db_registry as _dbreg
                with _dbreg.cursor(domain) as c:
                    yield c
                return
            except RuntimeError:
                pass
        from src.kernel.session_manager import db
        c = db.cursor()
        try:
            yield c
        finally:
            try:
                c.close()
            except Exception:
                pass
        return
    import sqlite3
    from src.kernel import session_manager as _sm
    from src.kernel.db_health import is_stale_error
    conn = None
    for _attempt in (1, 2):
        try:
            conn = sqlite3.connect(_sm._db_path, timeout=5)
            conn.execute("SELECT 1").fetchone()
            break
        except sqlite3.Error as _e:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
            conn = None
            if _attempt == 2 or not is_stale_error(_e):
                raise
    try:
        c = conn.cursor()
        try:
            yield c
        finally:
            try:
                c.close()
            except Exception:
                pass
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _read_with_retry(sql: str, params, fetch, domain: str = ""):
    import sqlite3
    from src.kernel.db_health import is_stale_error

    def _once():
        with reader(domain) as c:
            return fetch(c.execute(sql, params or ()))

    try:
        return _once()
    except sqlite3.Error as e:
        if not is_stale_error(e):
            raise
    return _once()


def read_all(sql: str, params=(), domain: str = "") -> list:
    return _read_with_retry(sql, params, lambda cur: cur.fetchall(), domain)


def read_one(sql: str, params=(), domain: str = "") -> tuple | None:
    return _read_with_retry(sql, params, lambda cur: cur.fetchone(), domain)
