"""分支守卫运行库两表（distributed_locks / branch_guard_state）幂等确保。

表归 runtime 域（`configs/table_ownership.json`），DDL 唯一来源是
`schema_ddl` 的两个常量。迁移 202612190004 / 202612240004 与 worker 安装/启动
自检共用这一份 ensure/verify 实现。

口径：
- `GRAPE_SKIP_DB_INIT` 置位即不碰 schema（蓝实例/执行侧 agent 由正式实例收敛）；
- 归属守卫按归属清单判定，非 runtime 域直接跳过；
- 两表均在位且列齐 = `present`；否则执行 DDL 后复检，复检仍缺表/缺列说明库内
  是对不上的旧表形态（`CREATE TABLE IF NOT EXISTS` 不改列），抛错不盖章。
"""
from __future__ import annotations

import os
from typing import Any

TABLE = "distributed_locks"
COLUMNS = ("lock_key", "holder", "locked_at", "expires_at", "update_at", "created_at")
BRANCH_GUARD_TABLE = "branch_guard_state"
BRANCH_GUARD_COLUMNS = (
    "repo_key", "head_branch", "expected_remote_sha", "pr_number",
    "base_branch", "updated_at", "pending_expected_sha", "pending_prev_sha",
)
TABLES = ((TABLE, COLUMNS), (BRANCH_GUARD_TABLE, BRANCH_GUARD_COLUMNS))
REPAIR_HINT = (
    "请重装/升级 worker 发行包，或在 worker 安装根目录执行 "
    "`python -m src.domains.runtime.distributed_locks_schema --ensure` "
    "（等价于执行迁移 202612190004 / 202612240004，幂等补建 "
    "distributed_locks / branch_guard_state）；修复前推送一律阻断，没有放行开关。"
)

CREATED = "created"
PRESENT = "present"
SKIPPED = "skipped"


def _skip_db_init() -> bool:
    """`GRAPE_SKIP_DB_INIT` 置位 = 本进程不碰 schema（与 db_setup 同口径）。"""
    return (os.environ.get("GRAPE_SKIP_DB_INIT") or "").strip().lower() in (
        "1", "true", "yes", "on")


def _foreign_domain() -> bool:
    """本进程不是 runtime 域 → 不建（归属清单不可用时按本域处理）。"""
    try:
        from src.kernel import table_ownership
        return any(table_ownership.should_skip(name) for name, _ in TABLES)
    except Exception:
        return False


def _runtime_conn(conn: Any = None) -> Any:
    if conn is not None:
        return conn
    from src.kernel.owner_db import db_pair
    runtime_conn, _lock = db_pair("runtime")
    return runtime_conn


def _columns(conn: Any, table: str = TABLE) -> list[str]:
    """当前连接上该表的列名清单（表不存在时为空）。"""
    from src.kernel.ddl_safety import table_columns
    return [str(c).lower() for c in table_columns(conn.cursor(), table)]


def _missing(columns: list[str], table: str = TABLE) -> list[str]:
    want = dict(TABLES)[table]
    got = set(columns)
    return [c for c in want if c not in got]


def _require_columns(table: str, columns: list[str], *, post_check: bool) -> list[str]:
    missing = _missing(columns, table)
    if not missing:
        return list(dict(TABLES)[table])
    if post_check:
        if not columns:
            raise RuntimeError(
                f"post_check 未收敛：{table} 表不存在（不盖章，下次启动重试）")
        raise RuntimeError(
            f"post_check 未收敛：{table} 缺列 {missing}（不盖章，下次启动重试）")
    raise RuntimeError(
        f"{table} 建表后仍缺列 {missing}（库内旧表形态与 DDL 不一致，"
        f"CREATE TABLE IF NOT EXISTS 不改列；需人工核对该表）")


def missing_tables_from_error(exc: Any) -> list[str]:
    text = str(exc or "").lower()
    return [name for name, _ in TABLES if name in text]


def repair_hint(tables: list[str] | None = None) -> str:
    names = "、".join([t for t in (tables or []) if t]) or (
        f"{TABLE} / {BRANCH_GUARD_TABLE}")
    return f"运行库缺表（{names}）：{REPAIR_HINT}"


def ensure_distributed_locks(conn: Any = None) -> str:
    """幂等确保两表在位，返回 `created` / `present` / `skipped`。

    `conn` 缺省取 runtime owner 连接（迁移路径：`db_pair("runtime")`，三库拓扑走自有
    DSN，单库/测试拓扑回落进程库）；启动自检传调用方本地连接，保证 DDL 落在 worker
    自己的库上。不取锁：单条 `CREATE TABLE IF NOT EXISTS` 幂等，取锁会与调用方已持的
    `db_lock`/迁移会话锁叠出新的锁序。
    """
    from src.kernel.config import log

    if _skip_db_init():
        log.info(f"{TABLE}/{BRANCH_GUARD_TABLE}: GRAPE_SKIP_DB_INIT 已置位，跳过建表")
        return SKIPPED
    if _foreign_domain():
        log.info(f"{TABLE}/{BRANCH_GUARD_TABLE}: 归属 runtime 域，本域跳过建表")
        return SKIPPED
    conn = _runtime_conn(conn)

    before = {name: _columns(conn, name) for name, _ in TABLES}
    if not any(_missing(before[name], name) for name, _ in TABLES):
        return PRESENT

    from src.domains.runtime.schema_ddl import (
        _BRANCH_GUARD_STATE_DDL, _DISTRIBUTED_LOCKS_DDL)
    conn.execute(_DISTRIBUTED_LOCKS_DDL)
    conn.execute(_BRANCH_GUARD_STATE_DDL)
    conn.commit()

    for name, _ in TABLES:
        _require_columns(name, _columns(conn, name), post_check=False)
    return CREATED if not all(before.values()) else PRESENT


def verify_branch_guard_tables(conn: Any = None) -> dict[str, list[str]]:
    """post_check：两表与各自列齐才通过，返回各表列清单；不齐抛错。"""
    target = _runtime_conn(conn)
    return {name: _require_columns(name, _columns(target, name), post_check=True)
            for name, _ in TABLES}


def verify_distributed_locks(conn: Any = None) -> list[str]:
    """post_check：两表与各自列齐才通过，返回 distributed_locks 列清单。"""
    return verify_branch_guard_tables(conn)[TABLE]


def startup_selfcheck(conn: Any = None) -> str:
    """worker 安装/启动自检：幂等补建两表并 post_check；失败抛出带恢复指引的错误。"""
    from src.kernel.config import log

    if _skip_db_init():
        log.info(f"schema self-check: GRAPE_SKIP_DB_INIT 已置位，跳过 "
                 f"{TABLE} / {BRANCH_GUARD_TABLE} 建表与校验")
        return SKIPPED
    if _foreign_domain():
        log.info(f"schema self-check: {TABLE} / {BRANCH_GUARD_TABLE} 归属 runtime 域，"
                 "本域跳过")
        return SKIPPED
    target = _runtime_conn(conn)
    try:
        state = ensure_distributed_locks(target)
        verify_branch_guard_tables(target)
    except Exception as exc:
        message = f"[{REASON_CODE_SCHEMA_MISSING}] {repair_hint(missing_tables_from_error(exc))}"
        message += f"（{exc.__class__.__name__}: {exc}）"
        log.error(f"schema self-check failed: {message}")
        raise RuntimeError(message) from exc
    log.info(f"schema self-check: {TABLE} / {BRANCH_GUARD_TABLE} {state}")
    return state


REASON_CODE_SCHEMA_MISSING = "schema-missing"


def _cli_main(argv: list[str] | None = None, conn: Any = None) -> int:
    import sys
    args = list(argv) if argv is not None else list(sys.argv[1:])
    if "--ensure" in args:
        try:
            state = startup_selfcheck(conn)
        except Exception as exc:
            print(f"[schema-missing] table={TABLE}/{BRANCH_GUARD_TABLE} "
                  f"exception_type={exc.__class__.__name__} reason_code={REASON_CODE_SCHEMA_MISSING} "
                  f"error={exc}", file=sys.stderr)
            print(f"修复指引: {repair_hint()}", file=sys.stderr)
            return 1
        print(f"schema-ok tables={TABLE},{BRANCH_GUARD_TABLE} state={state}")
        return 0
    if "--verify" in args:
        try:
            verify_branch_guard_tables(conn)
        except Exception as exc:
            print(f"[schema-missing] table={TABLE}/{BRANCH_GUARD_TABLE} "
                  f"exception_type={exc.__class__.__name__} reason_code={REASON_CODE_SCHEMA_MISSING} "
                  f"error={exc}", file=sys.stderr)
            print(f"修复指引: {repair_hint()}", file=sys.stderr)
            return 1
        print(f"schema-ok tables={TABLE},{BRANCH_GUARD_TABLE}")
        return 0
    print("usage: python -m src.domains.runtime.distributed_locks_schema "
          "--ensure | --verify", file=sys.stderr)
    return 2


def main(argv: list[str] | None = None, conn: Any = None) -> int:
    import sys
    args = list(argv) if argv is not None else list(sys.argv[1:])
    if _skip_db_init():
        from src.kernel.config import log
        log.info("schema self-check: GRAPE_SKIP_DB_INIT 已置位，跳过建表与校验（不执行任何 DDL）")
        print("schema-skipped reason=GRAPE_SKIP_DB_INIT")
        return 0
    if conn is None and any(a in args for a in ("--ensure", "--verify")):
        from src.kernel.session_manager import db as _process_db
        conn = _process_db
    return _cli_main(args, conn)


if __name__ == "__main__":
    raise SystemExit(main())