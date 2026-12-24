from __future__ import annotations

import argparse
import os
import sys

_MIGRATION_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(os.path.dirname(_MIGRATION_DIR))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

TABLE = "chat_conversations"
IDX = "idx_chat_conv_repo_issue"
DEDUPE_COL = "conv_dedupe_key"
FULL_COLS = ("user_id", "repo_key", "issue_number", "conv_type")
LOCK_NAME = "grape_migrate_chat_conv_partial_unique_010"

from src.kernel.mysql_compat import (
    CHAT_CONV_DEDUPE_COLUMN,
    CHAT_CONV_DEDUPE_COLUMN_DDL,
    CHAT_CONV_PARTIAL_UNIQUE_INDEX,
)

assert DEDUPE_COL == CHAT_CONV_DEDUPE_COLUMN
assert IDX == CHAT_CONV_PARTIAL_UNIQUE_INDEX


def _is_mysql(conn) -> bool:
    from src.kernel.mysql_compat import get_db_backend
    return get_db_backend() == "mysql"


def _fetchall(conn, sql: str, params=()):
    cur = conn.execute(sql, params) if params else conn.execute(sql)
    return cur.fetchall() or []


def _fetchone(conn, sql: str, params=()):
    cur = conn.execute(sql, params) if params else conn.execute(sql)
    return cur.fetchone()


def index_columns(conn, idx: str = IDX) -> list:
    rows = _fetchall(
        conn,
        "SELECT COLUMN_NAME FROM information_schema.statistics "
        "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s AND INDEX_NAME=%s "
        "ORDER BY SEQ_IN_INDEX",
        (TABLE, idx),
    )
    return [str(r[0]) for r in rows]


def column_exists(conn, col: str = DEDUPE_COL) -> bool:
    row = _fetchone(
        conn,
        "SELECT COUNT(*) FROM information_schema.columns "
        "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s AND COLUMN_NAME=%s",
        (TABLE, col),
    )
    return bool(row and int(row[0] or 0))


def duplicate_task_keys(conn, limit: int = 20) -> list:
    return _fetchall(
        conn,
        f"SELECT user_id, repo_key, issue_number, conv_type, COUNT(*) AS c "
        f"FROM {TABLE} "
        "WHERE issue_number > 0 AND repo_key <> '' AND conv_type = 'task' "
        "GROUP BY user_id, repo_key, issue_number, conv_type "
        "HAVING COUNT(*) > 1 LIMIT " + str(int(limit)),
    )


def duplicate_full_keys(conn, limit: int = 20) -> list:
    return _fetchall(
        conn,
        f"SELECT user_id, repo_key, issue_number, conv_type, COUNT(*) AS c "
        f"FROM {TABLE} "
        "GROUP BY user_id, repo_key, issue_number, conv_type "
        "HAVING COUNT(*) > 1 LIMIT " + str(int(limit)),
    )


def inspect(conn) -> dict:
    cols = index_columns(conn)
    return {
        "column_exists": column_exists(conn),
        "index_columns": cols,
        "on_dedupe": cols == [DEDUPE_COL],
        "old_full_unique": bool(cols) and tuple(cols) == FULL_COLS,
        "applied": cols == [DEDUPE_COL] and column_exists(conn),
    }


def _ensure_column(conn) -> None:
    if column_exists(conn):
        return
    conn.execute(f"ALTER TABLE `{TABLE}` ADD COLUMN {CHAT_CONV_DEDUPE_COLUMN_DDL}")
    conn.commit()


def _ensure_dedupe_index(conn) -> None:
    cols = index_columns(conn)
    if cols == [DEDUPE_COL]:
        return
    if cols:
        conn.execute(f"ALTER TABLE `{TABLE}` DROP INDEX `{IDX}`")
        conn.commit()
    conn.execute(
        f"CREATE UNIQUE INDEX `{IDX}` ON `{TABLE}` (`{DEDUPE_COL}`)")
    conn.commit()


def apply(conn) -> dict:
    if not _is_mysql(conn):
        raise RuntimeError(
            "010 只支持 MySQL：当前连接不是 MySQL（检查 DEVOPS_DB_BACKEND=mysql "
            "以及 DEVOPS_DB_* 是否指向 runtime 库）。SQLite 部分索引本就正确，无需迁移。")
    before = inspect(conn)
    if before["applied"]:
        return {"changed": False, "before": before, "after": before}
    dup = duplicate_task_keys(conn)
    if dup:
        raise RuntimeError(
            "存在重复的任务会话业务键，无法建立生成列唯一索引；请先清理后重跑："
            f"{dup}")
    _ensure_column(conn)
    _ensure_dedupe_index(conn)
    return {"changed": True, "before": before, "after": inspect(conn)}


def rollback(conn) -> dict:
    if not _is_mysql(conn):
        raise RuntimeError("010 回滚只支持 MySQL")
    dup = duplicate_full_keys(conn)
    if dup:
        raise RuntimeError(
            "回滚前置条件不满足：存在按 (user_id, repo_key, issue_number, conv_type) "
            "重复的会话行（多为合法的多 general 会话）。请先备份并清理重复 general 行，"
            f"否则全列唯一索引无法创建。重复键：{dup}")
    before = inspect(conn)
    cols = index_columns(conn)
    if cols == [DEDUPE_COL]:
        conn.execute(f"ALTER TABLE `{TABLE}` DROP INDEX `{IDX}`")
        conn.commit()
    if column_exists(conn):
        conn.execute(f"ALTER TABLE `{TABLE}` DROP COLUMN `{DEDUPE_COL}`")
        conn.commit()
    cols = index_columns(conn)
    if tuple(cols) != FULL_COLS:
        if cols:
            conn.execute(f"ALTER TABLE `{TABLE}` DROP INDEX `{IDX}`")
            conn.commit()
        conn.execute(
            f"CREATE UNIQUE INDEX `{IDX}` ON `{TABLE}` "
            f"({', '.join(f'`{c}`' for c in FULL_COLS)})")
        conn.commit()
    return {"changed": True, "before": before, "after": inspect(conn)}


def _print_inspect(conn, label: str, info: dict) -> None:
    print(f"[010] {label}: 列 {DEDUPE_COL}="
          f"{'存在' if info['column_exists'] else '缺失'}，"
          f"索引 {IDX} 列={info['index_columns'] or '缺失'}，"
          f"旧全列唯一={info['old_full_unique']}")
    if info["old_full_unique"]:
        print("[010] 检测到旧的全列唯一索引：将 DROP 并改为生成列唯一索引。")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="2026-12-03：chat_conversations 部分唯一索引 MySQL 等价迁移/回滚")
    parser.add_argument("--dry-run", action="store_true", help="只检查，不改表（默认）")
    parser.add_argument("--apply", action="store_true", help="执行迁移")
    parser.add_argument("--rollback", action="store_true", help="回滚到旧全列唯一索引")
    args = parser.parse_args(argv)
    if args.apply and args.rollback:
        print("[010] --apply 与 --rollback 不能同时给", file=sys.stderr)
        return 2

    from src.kernel import session_manager

    conn = session_manager.db
    backend = os.environ.get("DEVOPS_DB_BACKEND", "").lower()
    target = (f"mysql {os.environ.get('DEVOPS_DB_HOST', '?')}:"
              f"{os.environ.get('DEVOPS_DB_PORT', '3306')}/"
              f"{os.environ.get('DEVOPS_DB_NAME', '?')}") if backend == "mysql" else \
             os.environ.get("DEVOPS_DB_PATH") or "<session default>"
    print(f"[010] 目标库: {target}")
    if not _is_mysql(conn):
        print("[010] 当前不是 MySQL 后端：本迁移仅修 MySQL 端语义，SQLite 无需执行。",
              file=sys.stderr)
        return 2

    dconn_factory = getattr(conn, "dedicated_connection", None)
    if dconn_factory is None:
        print("[010] 当前 db 不支持 dedicated_connection，无法安全持有迁移锁。",
              file=sys.stderr)
        return 1
    from src.api.db_setup import _acquire_migrate_lock

    dconn = dconn_factory()
    acquired = False
    try:
        acquired, waited = _acquire_migrate_lock(dconn, LOCK_NAME)
        if not acquired:
            print(f"[010] 未拿到迁移锁 {LOCK_NAME}（已等待 {waited:.0f}s），"
                  "另一实例可能正在执行，稍后重试。", file=sys.stderr)
            return 1
        info = inspect(conn)
        _print_inspect(conn, "当前", info)
        if args.dry_run or not (args.apply or args.rollback):
            if args.rollback:
                dup = duplicate_full_keys(conn)
                print(f"[010] dry-run rollback：重复全列键 {len(dup)} 组"
                      + ("（回滚会被拒绝，需先清理）" if dup else "（可回滚）"))
            else:
                dup = duplicate_task_keys(conn)
                print(f"[010] dry-run apply：重复任务键 {len(dup)} 组"
                      + ("（迁移会失败，需先清理）" if dup else "；可直接 --apply"))
            return 0
        if args.rollback:
            report = rollback(conn)
            print("[010] 回滚完成")
        else:
            report = apply(conn)
            print("[010] 迁移完成" if report["changed"] else "[010] 已是目标形态，无需变更")
        _print_inspect(conn, "结果", report["after"])
        if args.rollback:
            if report["after"]["old_full_unique"] is not True:
                print("[010] 自检失败：旧全列唯一索引未恢复", file=sys.stderr)
                return 1
        else:
            if not report["after"]["applied"]:
                print("[010] 自检失败：生成列唯一索引未到位", file=sys.stderr)
                return 1
        return 0
    except RuntimeError as e:
        print(f"[010] {e}", file=sys.stderr)
        return 3
    finally:
        if acquired:
            try:
                _cur = dconn.cursor()
                _cur.execute("SELECT RELEASE_LOCK(%s)", (LOCK_NAME,))
                _cur.fetchone()
            except Exception:
                pass
        dconn.close()


if __name__ == "__main__":
    raise SystemExit(main())
