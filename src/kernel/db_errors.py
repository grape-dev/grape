from __future__ import annotations

import sqlite3

from src.kernel.db_registry import DomainUnavailable
from src.kernel.owner_db import OwnerDomainUnavailable

try:
    from pymysql import err as _pymysql_err

    _MYSQL_ERRORS: tuple = (_pymysql_err.MySQLError,)
except ImportError:
    _MYSQL_ERRORS = ()

DB_ERRORS: tuple = (
    sqlite3.Error,
    OSError,
    DomainUnavailable,
    OwnerDomainUnavailable,
) + _MYSQL_ERRORS

_MISSING_TABLE_MARKERS = (
    "no such table",
    "no such column",
    "doesn't exist",
    "unknown column",
    "unknown table",
)


def missing_schema(exc: BaseException) -> bool:
    args = getattr(exc, "args", ()) or ()
    if args and isinstance(args[0], int) and str(args[0]) in ("1051", "1054", "1146"):
        return True
    lowered = str(exc).lower()
    return any(marker in lowered for marker in _MISSING_TABLE_MARKERS)


def duplicate_key(exc: BaseException) -> bool:
    args = getattr(exc, "args", ()) or ()
    if args and isinstance(args[0], int) and args[0] == 1062:
        return True
    lowered = str(exc).lower()
    return "1062" in lowered or "duplicate" in lowered or "unique" in lowered


__all__ = ["DB_ERRORS", "duplicate_key", "missing_schema"]
