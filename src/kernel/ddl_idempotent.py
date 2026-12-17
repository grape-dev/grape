"""幂等运行期建索引：先按方言探测，重复对象错误码视为已达成。

运行期迁移会在每次进程启动与每轮巡检重复执行。目标索引已经存在就是目标状态，
不是失败；MySQL 用重复对象错误码（1050/1061）表达这一点。本模块先探
`information_schema` / `PRAGMA`，再执行建索引语句，并把并发启动时撞上的重复对象
错误码同样归为成功 —— 调用方因此既不会每轮重试，也不会为已满足的条件持续打
WARNING。补列复用 `ddl_safety.ensure_column`（同一套重复对象判定）。
"""
from __future__ import annotations

from src.kernel.db_health import is_sqlite_conn
from src.kernel.ddl_safety import is_existing_index_error, table_info_rows

_TEXT_TYPES = ("text", "tinytext", "mediumtext", "longtext",
               "blob", "tinyblob", "mediumblob", "longblob")


def column_type(conn, table: str, column: str) -> str:
    """列的声明类型（小写）；探不到返回空串。"""
    for row in table_info_rows(conn, table):
        if str(row[1]) == column:
            return str(row[2] or "").lower()
    return ""


def is_text_type(type_name: str) -> bool:
    """TEXT/BLOB 族在 MySQL 建索引必须带前缀长度。"""
    t = (type_name or "").lower()
    return any(t.startswith(kind) for kind in _TEXT_TYPES)


def index_exists(conn, table: str, index: str) -> bool:
    """索引是否已存在（SQLite PRAGMA index_list / MySQL information_schema）。"""
    if is_sqlite_conn(conn):
        try:
            rows = conn.execute(f"PRAGMA index_list({table})").fetchall()
            return any(len(r) > 1 and str(r[1]) == index for r in rows)
        except Exception:
            return False
    try:
        row = conn.execute(
            "SELECT COUNT(*) FROM information_schema.statistics "
            "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=? AND INDEX_NAME=?",
            (table, index)).fetchone()
        return bool(row and int(row[0] or 0))
    except Exception:
        return False


def ensure_index(conn, table: str, index: str, columns_sql: str) -> bool:
    """索引不存在才建；返回本次是否新增。

    `columns_sql` 由调用方按方言给出（MySQL TEXT 列需自带 `(N)` 前缀）。
    并发进程已先建上（1050/1061）时返回 False，不再上抛。
    """
    if index_exists(conn, table, index):
        return False
    try:
        conn.execute(f"CREATE INDEX {index} ON {table} ({columns_sql})")
    except Exception as e:
        if is_existing_index_error(e):
            return False
        raise
    return True