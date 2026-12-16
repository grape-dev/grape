"""迁移 005_outbox_purge_index（2026-11-13）—— outbox 保留期清理所需索引。

背景：outbox（grape_t_channel_outbound_card）只标记终态、从不删除 → 万人级折算
30 天 1.8M / 90 天 5.4M 行；`/api/im/status` 的未送达明细原先 `status<>'sent'` 全表扫，
200k 行 22ms、30 天后外推 199ms。

本迁移只做一件事（幂等）：建 (status, updated_at) 复合索引，供两处查询使用：
  - recent_undelivered：status IN ('pending','sending','failed','expired') ORDER BY updated_at DESC
  - purge_old_rows：status IN ('sent','failed','expired') AND updated_at < cutoff ORDER BY updated_at

用法：
    cd <repo-root>
    .venv/bin/python scripts/migrations/005_outbox_purge_index.py --dry-run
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


def _index_columns(conn) -> str:
    """索引列表达（按方言与列类型生成）。

    SQLite 不支持前缀索引。MySQL 对 TEXT/BLOB 列建索引必须给 key length，否则
    `updated_at`（004 定义为 TEXT）会以 1170 恒失败；`updated_at` 存
    `YYYY-MM-DD HH:MM:SS`，取前 20 个字符已覆盖完整排序/比较语义。
    """
    from src.kernel.db_health import is_sqlite_conn
    from src.kernel.ddl_idempotent import column_type, is_text_type
    if is_sqlite_conn(conn):
        return "status, updated_at"
    parts = []
    for col in ("status", "updated_at"):
        suffix = "(20)" if is_text_type(column_type(conn, _TABLE, col)) else ""
        parts.append(f"`{col}`{suffix}")
    return ", ".join(parts)


def ensure_purge_index(conn) -> bool:
    """建 (status, updated_at) 索引（幂等）。返回是否本次新建。

    先探索引是否存在（各进程/每轮启动重复执行），已存在或并发已建（1050/1061）
    不重试、不告警；建后回读索引存在性，避免缺索引静默退化为全表扫描。
    失败只 warning 不阻断启动（索引缺失只影响性能，不影响功能）。
    """
    from src.kernel.ddl_idempotent import ensure_index, index_exists
    try:
        created = ensure_index(conn, _TABLE, _IDX, _index_columns(conn))
        conn.commit()
    except Exception as e:
        _log.warning("[005] ensure purge index failed: %s", e)
        created = False
    if not index_exists(conn, _TABLE, _IDX):
        _log.error("[005] purge index %s missing after ensure; purge/undelivered "
                   "scans on %s will full-scan", _IDX, _TABLE)
        return False
    return created


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser(description="outbox purge index migration")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--db", default=os.environ.get("DEVOPS_DB_PATH", ""))
    args = parser.parse_args()

    sys.path.insert(0, _REPO_ROOT)
    from src.domains.runtime.im.engine_wiring import _connect, default_db_path

    db_path = args.db or default_db_path()
    conn = _connect(db_path)
    try:
        if args.dry_run:
            print(f"[005] dry-run: would CREATE INDEX IF NOT EXISTS {_IDX} "
                  f"ON {_TABLE} (status, updated_at) -> {db_path}")
            return 0
        created = ensure_purge_index(conn)
        print(f"[005] index {_IDX}: {'created' if created else 'already present'}")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    raise SystemExit(main())