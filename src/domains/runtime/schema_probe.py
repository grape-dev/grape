

def _is_mysql() -> bool:
    try:
        from src.kernel.session_manager import _is_mysql_backend
        return bool(_is_mysql_backend())
    except Exception:
        return False


def column_exists(cursor, table: str, column: str) -> bool:
    if not table or not column:
        return False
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
        return False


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
