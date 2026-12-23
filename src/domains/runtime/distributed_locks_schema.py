"""distributed_locks 幂等确保（迁移 202612170004 与启动自检共用这一份实现）。

表归 runtime 域（`configs/table_ownership.json`），DDL 唯一来源是
`schema_ddl._DISTRIBUTED_LOCKS_DDL`。老轨 `db_setup._NEW_TABLES` 只在新装库首跑，
存量库盖章后整段不执行；worker 独立进程也不跑域迁移 —— 两条路径都得能把表补出来，
所以这里只留一个 ensure：注册式迁移补共享库，启动自检补 worker 本地库。

口径：
- `GRAPE_SKIP_DB_INIT` 置位即不碰 schema（蓝实例/执行侧 agent 由正式实例收敛）；
- 归属守卫按归属清单判定，非 runtime 域直接跳过（拆库后不允许各域各建一份）；
- 表在且六列齐 = `present`；否则执行 DDL 后复检，复检仍缺列说明库内是对不上的旧表
  （`CREATE TABLE IF NOT EXISTS` 不改列），抛错由迁移执行器不盖章、下次启动重试。
"""
from __future__ import annotations

import os
from typing import Any

TABLE = "distributed_locks"
COLUMNS = ("lock_key", "holder", "locked_at", "expires_at", "update_at", "created_at")
REPAIR_HINT = "请重装/升级 worker 发行包或手工执行迁移 202612170004 后重试"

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
        return table_ownership.should_skip(TABLE)
    except Exception:
        return False


def _runtime_conn(conn: Any = None) -> Any:
    if conn is not None:
        return conn
    from src.kernel.owner_db import db_pair
    runtime_conn, _lock = db_pair("runtime")
    return runtime_conn


def _columns(conn: Any) -> list[str]:
    """当前连接上该表的列名清单（表不存在时为空）。"""
    from src.kernel.ddl_safety import table_columns
    return [str(c).lower() for c in table_columns(conn.cursor(), TABLE)]


def _missing(columns: list[str]) -> list[str]:
    got = set(columns)
    return [c for c in COLUMNS if c not in got]


def _require_columns(columns: list[str], *, post_check: bool) -> list[str]:
    missing = _missing(columns)
    if not missing:
        return list(COLUMNS)
    if post_check:
        if not columns:
            raise RuntimeError(
                f"202612170004 post_check 未收敛：{TABLE} 表不存在（不盖章，下次启动重试）")
        raise RuntimeError(
            f"202612170004 post_check 未收敛：{TABLE} 缺列 {missing}（不盖章，下次启动重试）")
    raise RuntimeError(
        f"{TABLE} 建表后仍缺列 {missing}（库内旧表形态与 DDL 不一致，"
        f"CREATE TABLE IF NOT EXISTS 不改列；需人工核对该表）")


def ensure_distributed_locks(conn: Any = None) -> str:
    """幂等确保 `distributed_locks` 在位，返回 `created` / `present` / `skipped`。

    `conn` 缺省取 runtime owner 连接（迁移路径：`db_pair("runtime")`，三库拓扑走自有
    DSN，单库/测试拓扑回落进程库）；启动自检传调用方本地连接，保证 DDL 落在 worker
    自己的库上。不取锁：单条 `CREATE TABLE IF NOT EXISTS` 幂等，取锁会与调用方已持的
    `db_lock`/迁移会话锁叠出新的锁序。
    """
    from src.kernel.config import log

    if _skip_db_init():
        log.info(f"{TABLE}: GRAPE_SKIP_DB_INIT 已置位，跳过建表")
        return SKIPPED
    if _foreign_domain():
        log.info(f"{TABLE}: 归属 runtime 域，本域跳过建表")
        return SKIPPED
    conn = _runtime_conn(conn)

    before = _columns(conn)
    if not _missing(before):
        return PRESENT

    from src.domains.runtime.schema_ddl import _DISTRIBUTED_LOCKS_DDL
    conn.execute(_DISTRIBUTED_LOCKS_DDL)
    conn.commit()

    _require_columns(_columns(conn), post_check=False)
    return CREATED if not before else PRESENT


def verify_distributed_locks(conn: Any = None) -> list[str]:
    """post_check：表与六列齐才通过，返回列清单；不齐抛错（迁移不盖章）。"""
    columns = _columns(_runtime_conn(conn))
    return _require_columns(columns, post_check=True)