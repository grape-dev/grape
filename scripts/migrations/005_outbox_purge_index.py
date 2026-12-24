from __future__ import annotations

import logging
import os
import sys

_log = logging.getLogger(__name__)

_MIGRATION_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(os.path.dirname(_MIGRATION_DIR))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

_TABLE = "grape_t_channel_outbound_card"
_IDX = "idx_outbound_card_status_updated"
_INDEXED_COLUMNS = ("status", "updated_at")


def _index_columns(conn) -> str:
    from src.kernel.db_health import is_sqlite_conn
    from src.kernel.ddl_idempotent import column_type, is_text_type
    if is_sqlite_conn(conn):
        return ", ".join(_INDEXED_COLUMNS)
    parts = []
    for col in _INDEXED_COLUMNS:
        suffix = "(20)" if is_text_type(column_type(conn, _TABLE, col)) else ""
        parts.append(f"`{col}`{suffix}")
    return ", ".join(parts)


def _index_parts(conn) -> list:
    from src.kernel.db_health import is_sqlite_conn
    if is_sqlite_conn(conn):
        try:
            rows = conn.execute(f"PRAGMA index_info({_IDX})").fetchall()
        except Exception:
            return []
        return [(int(r[0]), str(r[2]), None) for r in rows]
    try:
        rows = conn.execute(
            "SELECT SEQ_IN_INDEX, COLUMN_NAME, SUB_PART FROM information_schema.statistics "
            "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=? AND INDEX_NAME=? "
            "ORDER BY SEQ_IN_INDEX",
            (_TABLE, _IDX)).fetchall()
    except Exception:
        return []
    return [(int(r[0]), str(r[1]), r[2]) for r in rows]


def _index_usable(conn) -> bool:
    from src.kernel.db_health import is_sqlite_conn
    from src.kernel.ddl_idempotent import column_type, is_text_type
    parts = {name: sub for _, name, sub in _index_parts(conn)}
    if any(col not in parts for col in _INDEXED_COLUMNS):
        return False
    if is_sqlite_conn(conn):
        return True
    if parts["updated_at"]:
        return True
    return not is_text_type(column_type(conn, _TABLE, "updated_at"))


def _describe(conn) -> bool:
    from src.kernel.ddl_idempotent import column_type, index_exists
    for col in _INDEXED_COLUMNS:
        print(f"[005] column {col}: {column_type(conn, _TABLE, col) or 'missing'}")
    print(f"[005] index {_IDX}: {'present' if index_exists(conn, _TABLE, _IDX) else 'absent'}")
    existing = [f"{name}({sub})" if sub else name for _, name, sub in _index_parts(conn)]
    print(f"[005] index columns: ({', '.join(existing)})" if existing else "[005] index columns: -")
    print(f"[005] index columns to create: ({_index_columns(conn)})")
    return _index_usable(conn)


def ensure_purge_index(conn) -> bool:
    from src.kernel.ddl_idempotent import ensure_index
    try:
        created = ensure_index(conn, _TABLE, _IDX, _index_columns(conn))
        conn.commit()
    except Exception as e:
        _log.warning("[005] ensure purge index failed: %s", e)
        created = False
    if not _index_usable(conn):
        _log.error("[005] purge index %s unusable (columns %s, expected %s); "
                   "purge/undelivered scans on %s will full-scan",
                   _IDX, _index_parts(conn), _index_columns(conn), _TABLE)
        return False
    return created


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser(description="outbox purge index migration")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--verify", action="store_true",
                        help="只校验索引是否存在且可用（缺则退出 1）")
    parser.add_argument("--db", default=os.environ.get("DEVOPS_DB_PATH", ""))
    args = parser.parse_args()

    sys.path.insert(0, _REPO_ROOT)
    from src.domains.runtime.im.engine_wiring import _connect, default_db_path

    db_path = args.db or default_db_path()
    conn = _connect(db_path)
    try:
        if args.dry_run:
            print(f"[005] dry-run -> {db_path}")
            _describe(conn)
            return 0
        if args.verify:
            print(f"[005] verify -> {db_path}")
            ok = _describe(conn)
            print(f"[005] index usable: {'yes' if ok else 'no'}")
            return 0 if ok else 1
        created = ensure_purge_index(conn)
        print(f"[005] index {_IDX}: {'created' if created else 'already present'}")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    raise SystemExit(main())
