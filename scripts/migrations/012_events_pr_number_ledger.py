"""Issue #7715：events.pr_number 影子列 + (repo_key, pr_number, seq) 索引迁移/回滚。

用法：
  python3 scripts/migrations/012_events_pr_number_ledger.py                 # dry-run
  python3 scripts/migrations/012_events_pr_number_ledger.py --apply
  python3 scripts/migrations/012_events_pr_number_ledger.py --rollback --dry-run
  python3 scripts/migrations/012_events_pr_number_ledger.py --rollback

迁移动作（幂等）：补 ``events.pr_number`` 列、建 ``idx_events_repo_pr_seq`` 索引、
按 payload 回填存量行。DDL/回填直接走数据库连接执行，不获取应用进程级 db_lock；
MySQL 侧用命名锁串行化多实例迁移。回滚删除索引与影子列，随后查询回退到
``payload LIKE`` 路径。
"""
from __future__ import annotations

import argparse
import os
import sys

_MIGRATION_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(os.path.dirname(_MIGRATION_DIR))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from src.domains.runtime.migrations import events_pr_number_column as mig  # noqa: E402

LOCK_NAME = "grape_migrate_events_pr_number_012"


def _is_mysql(conn) -> bool:
    from src.kernel.mysql_compat import get_db_backend
    return get_db_backend() == "mysql"


def _inspect(c) -> dict:
    cols = {r[1] for r in (c.execute(f"PRAGMA table_info({mig.TABLE})").fetchall() or [])}
    return {
        "column_exists": mig.COLUMN in cols,
        "index_exists": mig._index_present(c),
    }


def _print_inspect(c, label: str) -> None:
    info = _inspect(c)
    print(f"[012] {label}: 列 {mig.COLUMN}="
          f"{'存在' if info['column_exists'] else '缺失'}，"
          f"索引 {mig.INDEX_NAME}="
          f"{'存在' if info['index_exists'] else '缺失'}")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Issue #7715：events.pr_number 影子列/索引迁移与回滚")
    parser.add_argument("--dry-run", action="store_true", help="只检查，不改表（默认）")
    parser.add_argument("--apply", action="store_true", help="执行迁移")
    parser.add_argument("--rollback", action="store_true", help="回滚迁移")
    args = parser.parse_args(argv)
    if args.apply and args.rollback:
        print("[012] --apply 与 --rollback 不能同时给", file=sys.stderr)
        return 2

    from src.kernel import session_manager

    conn = session_manager.db
    backend = "mysql" if _is_mysql(conn) else "sqlite"
    target = (f"mysql {os.environ.get('DEVOPS_DB_HOST', '?')}:"
              f"{os.environ.get('DEVOPS_DB_PORT', '3306')}/"
              f"{os.environ.get('DEVOPS_DB_NAME', '?')}") if backend == "mysql" else \
             os.environ.get("DEVOPS_DB_PATH") or "<session default>"
    print(f"[012] 目标库: {target}")

    dconn = None
    acquired = False
    if backend == "mysql":
        dconn_factory = getattr(conn, "dedicated_connection", None)
        if dconn_factory is None:
            print("[012] 当前 db 不支持 dedicated_connection，无法安全持有迁移锁。",
                  file=sys.stderr)
            return 1
        from src.api.db_setup import _acquire_migrate_lock
        dconn = dconn_factory()
        acquired, waited = _acquire_migrate_lock(dconn, LOCK_NAME)
        if not acquired:
            dconn.close()
            print(f"[012] 未拿到迁移锁 {LOCK_NAME}（已等待 {waited:.0f}s），稍后重试。",
                  file=sys.stderr)
            return 1
    try:
        _print_inspect(conn.cursor(), "当前")
        if args.dry_run or not (args.apply or args.rollback):
            return 0
        if args.rollback:
            report = mig.rollback_events_pr_number(conn)
            print(f"[012] 回滚完成: {report}")
        else:
            report = mig.ensure_events_pr_number_column(conn)
            print(f"[012] 迁移完成: {report}")
        _print_inspect(conn.cursor(), "结果")
        return 0
    except Exception as e:  # noqa: BLE001 - 运维入口打印真实错误并返回非零
        print(f"[012] 失败: {type(e).__name__}: {e}", file=sys.stderr)
        return 3
    finally:
        if dconn is not None:
            if acquired:
                try:
                    _cur = dconn.cursor()
                    _cur.execute("SELECT RELEASE_LOCK(%s)", (LOCK_NAME,))
                    _cur.fetchone()
                except Exception as e:
                    print(f"[012] 释放迁移锁 {LOCK_NAME} 失败: {e}", file=sys.stderr)
            dconn.close()


if __name__ == "__main__":
    raise SystemExit(main())
