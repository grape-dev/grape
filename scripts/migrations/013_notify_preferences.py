"""迁移 013_notify_preferences（Issue #7901）—— IM 通知用户级偏好表（幂等）。

建表 SQL 写成 SQLite 方言，MySQL 侧经 src.kernel.mysql_compat.translate_sql 自动翻译；
DDL 真源为 src/domains/mgmt/schema_ddl.py::_NOTIFY_PREF_DDL。
幂等：CREATE TABLE IF NOT EXISTS，可重复执行；DDL 字符串内不写 -- 注释。

用法：

    cd <repo-root>
    python3 scripts/migrations/013_notify_preferences.py --dry-run
    python3 scripts/migrations/013_notify_preferences.py
"""
from __future__ import annotations

import argparse
import os
import sys

_MIGRATION_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(os.path.dirname(_MIGRATION_DIR))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from src.domains.mgmt.schema_ddl import _NOTIFY_PREF_DDL as DDL  # noqa: E402

TABLE = "grape_t_notify_pref"
COLUMNS = (
    "user_id", "repo_key",
    "master", "kind_task", "kind_awaiting", "kind_pending_review",
    "kind_done", "kind_error", "kind_handoff_alert", "kind_pipeline_failed",
    "updated_at",
)


def _columns(conn) -> list[str]:
    try:
        return [r[1] for r in conn.execute(f"PRAGMA table_info({TABLE})").fetchall()]
    except Exception:
        try:
            rows = conn.execute(
                "SELECT COLUMN_NAME FROM information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=?", (TABLE,)
            ).fetchall()
            return [r[0] for r in rows]
        except Exception:
            return []


def ensure_notify_preferences(conn) -> dict:
    conn.execute(DDL)
    conn.commit()
    cols = _columns(conn)
    return {"table": TABLE, "columns": len(cols),
            "missing": [c for c in COLUMNS if c not in cols]}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="ensure notify preference table (idempotent)")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args(argv)
    if args.dry_run and args.apply:
        print("--dry-run 与 --apply 不能同时给", file=sys.stderr)
        return 2

    from src.kernel.session_manager import db
    backend = "mysql" if os.environ.get("DEVOPS_DB_BACKEND", "").lower() == "mysql" else "sqlite"
    cols_before = _columns(db)
    if args.dry_run:
        print(f"backend={backend} dry_run=True table={TABLE} exists={bool(cols_before)}")
        print("done (no changes applied)")
        return 0
    report = ensure_notify_preferences(db)
    print(f"backend={backend} table={TABLE} ensured columns={report['columns']} "
          f"missing={report['missing'] or 'none'}")
    return 0 if not report["missing"] else 1


if __name__ == "__main__":
    sys.exit(main())
