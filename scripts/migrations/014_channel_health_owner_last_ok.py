"""迁移 014_channel_health_owner_last_ok（Issue #6816）—— IM 侧幂等补列。

背景：渠道健康仓储按全列读写 ``owner_id`` / ``last_ok_at``（Issue #6662 新增列），
新装库由 ``runtime/schema_ddl._CHANNEL_HEALTH_DDL`` 直接带列；存量库的列
由平台迁移 202612110002 补，而 MySQL 分库拓扑（``GRAPE_IM_DB_NAME`` 指向独立 IM 库）
下平台迁移只跑平台库，IM 引擎实际读写的库里列永远补不上 → load/upsert 恒 1054。

本迁移挂在 IM 引擎启动链（``engine_wiring.run_startup_migration``）上，在 IM 引擎
自己的连接上补列，不依赖平台进程是否跑过迁移。列定义直接复用平台迁移的
``TABLE`` / ``COLUMNS`` 常量，与平台迁移同源。

幂等：先探列（SQLite PRAGMA table_info / MySQL information_schema）再 ALTER。
可重复执行；DDL 不写 ``--`` 注释（MySQLCompatDB 按 ``;`` 切句，注释会破坏方言翻译）。

用法：

    cd <repo-root>
    .venv/bin/python scripts/migrations/014_channel_health_owner_last_ok.py --dry-run
    .venv/bin/python scripts/migrations/014_channel_health_owner_last_ok.py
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

def _skip_db_init() -> bool:
    return (os.environ.get("GRAPE_SKIP_DB_INIT") or "").strip().lower() in (
        "1", "true", "yes", "on",
    )


def _skip_db_init_logged(table: str) -> bool:
    if not _skip_db_init():
        return False
    _log.info("[014] GRAPE_SKIP_DB_INIT 已置位，跳过 %s 补列（蓝实例不碰 schema，由正式实例收敛）", table)
    return True


def _columns(conn, table: str) -> list:
    """列名列表；表不在本库返回空列表，探列本身失败 raise（不吞错）。

    后端判别走 ``is_sqlite_conn``（含 SelfHealingSQLiteDB 代理），SQLite 走
    PRAGMA table_info、其余走 information_schema；探列异常向上传播，由调用方
    区分「表不在本库」（空列表）与「探列失败」（异常），不静默混同。
    """
    from src.kernel.db_health import is_sqlite_conn
    if is_sqlite_conn(conn):
        return [r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()]
    rows = conn.execute(
        "SELECT COLUMN_NAME FROM information_schema.COLUMNS "
        "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=?", (table,)
    ).fetchall()
    return [r[0] for r in rows]


def ensure_owner_last_ok_columns(conn) -> list:
    """幂等补 ``owner_id`` / ``last_ok_at``；返回本次新增的列名列表。

    conn 是 IM 引擎连接（读写健康态的那个库）。表不在本库时不建表：新库建表
    由启动链的 ``_CHANNEL_HEALTH_DDL`` 带列，本函数只给存量表补列。
    补列失败 raise（列缺失会让健康态恒 1054，静默通过比失败更危险）。
    """
    from src.domains.runtime.migrations.channel_health_owner_last_ok import COLUMNS, TABLE
    if _skip_db_init_logged(TABLE):
        return []
    from src.kernel.ddl_safety import ensure_column
    existing = _columns(conn, TABLE)
    if not existing:
        _log.info("[014] %s 不在本库（新库由建表 DDL 直带列）", TABLE)
        return []
    c = conn.cursor()
    added: list = []
    for name, ddl in COLUMNS:
        if name in existing:
            continue
        ensure_column(c, TABLE, name, ddl, strict=True, raise_on_guard=True)
        added.append(name)
    if added:
        conn.commit()
    return added


def main() -> int:
    import argparse

    ap = argparse.ArgumentParser(description="channel health owner/last_ok_at columns (idempotent)")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--db", default=os.environ.get("DEVOPS_DB_PATH", ""))
    args = ap.parse_args()

    from src.domains.runtime.migrations.channel_health_owner_last_ok import COLUMNS, TABLE
    if _skip_db_init_logged(TABLE):
        print("skipped: GRAPE_SKIP_DB_INIT")
        return 0
    from src.domains.runtime.im.engine_wiring import _connect, default_db_path, _is_mysql_backend
    backend = "mysql" if _is_mysql_backend() else "sqlite"
    conn = _connect(args.db or default_db_path())
    try:
        cols_before = _columns(conn, TABLE)
        missing = [c for c, _ in COLUMNS if c not in cols_before]
        if args.dry_run:
            print(f"backend={backend} dry_run=True table={TABLE}")
            for c in missing:
                print(f"  would_add {c}")
            print("done (no changes applied)")
            return 0
        added = ensure_owner_last_ok_columns(conn)
        print(f"backend={backend} table={TABLE} added={added or 'nothing (idempotent)'}")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
