"""迁移 005_outbox_purge_index（2026-11-13）—— outbox 保留期清理所需索引。

背景：outbox（grape_t_channel_outbound_card）只标记终态、从不删除 → 万人级折算
30 天 1.8M / 90 天 5.4M 行；`/api/im/status` 的未送达明细原先 `status<>'sent'` 全表扫，
200k 行 22ms、30 天后外推 199ms。

本迁移只做一件事（幂等）：建 (status, updated_at) 复合索引，供两处查询使用：
  - recent_undelivered：status IN ('pending','sending','failed','expired') ORDER BY updated_at DESC
  - purge_old_rows：status IN ('sent','failed','expired') AND updated_at < cutoff ORDER BY updated_at

用法：
    cd <repo-root>
    .venv/bin/python scripts/migrations/005_outbox_purge_index.py --dry-run   # 输出实际列类型/索引现状
    .venv/bin/python scripts/migrations/005_outbox_purge_index.py --verify     # 只校验，缺索引/前缀即退出 1
    .venv/bin/python scripts/migrations/005_outbox_purge_index.py
"""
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
    """索引列表达式（按方言与列类型生成）。

    SQLite 不支持前缀索引。MySQL 对 TEXT/BLOB 列建索引必须给 key length，否则
    1170 恒失败；`updated_at` 存 `YYYY-MM-DD HH:MM:SS` 的 TEXT，取前 20 个字符已
    覆盖完整排序/比较语义。列已是 DATETIME 时按整列建。
    """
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
    """现有索引的 `(SEQ_IN_INDEX, COLUMN_NAME, SUB_PART)`；SUB_PART 为 None 表示整列。

    索引不存在或探测失败返回空列表 —— 调用方按「索引不可用」处理，不得把
    「探不到」当成「已建成」。
    """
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
    """索引可支撑 `status` + `updated_at` 查询：两列都在位，且 `updated_at` 带前缀长度
    或该列已不是 TEXT 族（MySQL 上全列索引仅对非 TEXT 列合法；SQLite 无前缀索引，
    TEXT 列整列索引即合法）。"""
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
    """输出实际列类型、索引现状与待建表达式；返回索引当前是否可用（--dry-run/--verify 共用）。"""
    from src.kernel.ddl_idempotent import column_type, index_exists
    for col in _INDEXED_COLUMNS:
        print(f"[005] column {col}: {column_type(conn, _TABLE, col) or 'missing'}")
    print(f"[005] index {_IDX}: {'present' if index_exists(conn, _TABLE, _IDX) else 'absent'}")
    existing = [f"{name}({sub})" if sub else name for _, name, sub in _index_parts(conn)]
    print(f"[005] index columns: ({', '.join(existing)})" if existing else "[005] index columns: -")
    print(f"[005] index columns to create: ({_index_columns(conn)})")
    return _index_usable(conn)


def ensure_purge_index(conn) -> bool:
    """建 (status, updated_at) 索引（幂等）。返回是否本次新建。

    索引已存在或并发已建（1050/1061）不重试、不告警；建后回读索引列，确认
    `updated_at` 带前缀长度或已不是 TEXT 族，避免索引名在位却不可用（缺前缀的
    全列索引在 MySQL 上建不出来，同名错列索引则会静默退化全表扫描）。
    失败只 warning 不阻断启动（索引缺失只影响性能，不影响功能）。
    """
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