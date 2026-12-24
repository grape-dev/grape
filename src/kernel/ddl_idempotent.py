from __future__ import annotations

from src.kernel.db_health import is_sqlite_conn
from src.kernel.ddl_safety import is_existing_index_error, table_info_rows

_TEXT_TYPES = ("text", "tinytext", "mediumtext", "longtext",
               "blob", "tinyblob", "mediumblob", "longblob")


def column_type(conn, table: str, column: str) -> str:
    for row in table_info_rows(conn, table):
        if str(row[1]) == column:
            return str(row[2] or "").lower()
    return ""


def is_text_type(type_name: str) -> bool:
    t = (type_name or "").lower()
    return any(t.startswith(kind) for kind in _TEXT_TYPES)


def index_exists(conn, table: str, index: str) -> bool:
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
    if index_exists(conn, table, index):
        return False
    try:
        conn.execute(f"CREATE INDEX {index} ON {table} ({columns_sql})")
    except Exception as e:
        if is_existing_index_error(e):
            return False
        raise
    return True
