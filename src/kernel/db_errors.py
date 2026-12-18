"""Schema-drift error classification shared by every layer.

A worker process keeps a **local** SQLite database that is built by whoever
shipped that worker: it lags behind the code by design (agent never touches the
master DB). Queries against a table or column that this local DB does not have
are therefore not failures — they are "this installation has no such data".
Logging them at WARNING makes a healthy worker look broken (measured: 59
warnings per sweeper round, forever).

Only genuinely unexpected errors keep the WARNING level.

本模块同时提供「运行时数据库故障」具名集合 ``DB_ERRORS``：降级型捕获（台账/投影
不可用不得拖垮主流程）应捕获它，而不是 ``except Exception``（CS3-02）。编程错误
（KeyError/AttributeError/TypeError…）不在集合内，照常冒泡。
"""
from __future__ import annotations

import sqlite3

from src.kernel.db_registry import DomainUnavailable
from src.kernel.owner_db import OwnerDomainUnavailable

try:  # worker 精简包可能不带 pymysql
    from pymysql import err as _pymysql_err

    _MYSQL_ERRORS: tuple = (_pymysql_err.MySQLError,)
except ImportError:  # pragma: no cover - 精简包路径
    _MYSQL_ERRORS = ()

#: 运行时数据库故障：sqlite/MySQL 驱动异常、连接层 I/O、三库拓扑下目标域未配置。
#: 语义 = 「这次读/写没拿到数据」，调用方可以按未知/空值降级并留痕。
DB_ERRORS: tuple = (
    sqlite3.Error,
    OSError,
    DomainUnavailable,
    OwnerDomainUnavailable,
) + _MYSQL_ERRORS

_MISSING_TABLE_MARKERS = (
    "no such table",        # SQLite
    "no such column",       # SQLite
    "doesn't exist",        # MySQL 1146 (table) 表述
    "unknown column",       # MySQL 1054
    "unknown table",        # MySQL 1051
)


def missing_schema(exc: BaseException) -> bool:
    """True when *exc* means「表/列不存在」rather than a real runtime fault.

    Covers SQLite (`no such table` / `no such column`) and MySQL
    (1146 / 1054 / 1051). Accepts pymysql exceptions whose ``args[0]`` is the
    numeric error code as well as wrapped messages.
    """
    args = getattr(exc, "args", ()) or ()
    if args and isinstance(args[0], int) and str(args[0]) in ("1051", "1054", "1146"):
        return True
    lowered = str(exc).lower()
    return any(marker in lowered for marker in _MISSING_TABLE_MARKERS)


__all__ = ["DB_ERRORS", "missing_schema"]
