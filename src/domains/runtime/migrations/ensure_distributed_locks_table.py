"""distributed_locks 补建到 runtime 域库（迁移 202612170004，Issue #7196）。

这张表只在老轨 `db_setup._NEW_TABLES`（`_create_tables`）里，没有任何注册式迁移负责
建它：老轨只在新装库首跑（存量库被 legacy-stamp 盖章后整段不执行），worker 独立进程
也不跑域迁移 —— 守卫经 `src.kernel.lock` 抢锁时抛 `no such table: distributed_locks`，
租约/漂移校验实际失效（异常被 fail-open 吞掉）。

DDL 取自 `schema_ddl._DISTRIBUTED_LOCKS_DDL`（唯一来源），ensure 与启动自检共用
`distributed_locks_schema.ensure_distributed_locks`（唯一实现），本模块只负责把它
登记成迁移并在 owner 连接上执行。

domains=("runtime",)：只有 runtime 角色的进程会跑这一条；连接走 `ds._migration_conn`
取 owner 域连接，非 runtime 库（视图/别家库）由 table_ownership 守卫跳过。

取号：本树已登记到 202612170002，202612170003 留给在途同周分支，顺延取 202612170004。
"""
from __future__ import annotations

from src.domains.runtime.distributed_locks_schema import (
    ensure_distributed_locks,
    verify_distributed_locks,
)


def ensure_distributed_locks_table() -> None:
    """在 owner 域（runtime）库确保 distributed_locks 在位；幂等。"""
    from src.api import db_setup as ds
    from src.kernel.config import log

    state = ensure_distributed_locks(ds._migration_conn("runtime"))
    log.info(f"202612170004: distributed_locks {state}（CREATE TABLE IF NOT EXISTS）")


def verify_distributed_locks_table(conn=None) -> list:
    """post_check：表与六列齐才盖章（失败抛错，下次启动重试）。"""
    from src.api import db_setup as ds
    from src.kernel.config import log

    target = conn if conn is not None else ds._migration_conn("runtime")
    columns = verify_distributed_locks(target)
    log.info(f"202612170004 post_check 通过：distributed_locks 与 {len(columns)} 列在位")
    return columns


MIGRATION = {
    "version": "202612170004",
    "name": "ensure-distributed-locks-table",
    "kind": "safe",
    "fn": ensure_distributed_locks_table,
    "domains": ("runtime",),
    "post_check": verify_distributed_locks_table,
}