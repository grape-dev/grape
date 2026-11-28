"""run_id 全局唯一注册表（迁移 202611270006，Issue #4913）。

uuid4 碰撞概率极低但非零；claim/takeover 并发生成 run_id 时需要一个跨进程
原子占位点，冲突必须显式报错而不是静默复用。注册表以 ``run_id`` 为主键
（UNIQUE），由 runtime 域进程在 ``db_pair("runtime")`` 上创建。

- 新表必须走 ``register_migration``（架构闸判例 #4088/#785/#995）：只加进冻结
  老轨 ``_NEW_TABLES`` 对存量库无效；
- 缺表时 ``run_identity.allocate_run_id`` 退化为跨表存在性检查（滚动升级窗口），
  不阻断 claim 主链路；
- ``post_check`` 断言表在场才盖章。
"""
from __future__ import annotations

_TABLE = "grape_t_run_id_registry"

_DDL = (
    f"CREATE TABLE IF NOT EXISTS {_TABLE} (\n"
    "    run_id     VARCHAR(64) NOT NULL PRIMARY KEY,\n"
    "    task_id    VARCHAR(128) NOT NULL DEFAULT '',\n"
    "    created_at VARCHAR(40) NOT NULL DEFAULT ''\n"
    ")"
)


def _ensure_run_id_registry_table() -> None:
    from src.kernel.config import log
    from src.kernel.owner_db import db_pair

    db, lock = db_pair("runtime")
    with lock:
        c = db.cursor()
        c.execute(_DDL)
        db.commit()
    log.info(f"202611270006: ensured {_TABLE} (CREATE TABLE IF NOT EXISTS)")


def _verify_run_id_registry_table() -> None:
    from src.api import db_setup as ds
    from src.kernel.config import log
    from src.kernel.owner_db import db_pair

    db, _lock = db_pair("runtime")
    c = db.cursor()
    if not ds._table_present(c, _TABLE):
        raise RuntimeError(
            f"202611270006 post_check 未收敛：{_TABLE} 不在库（不盖章，下次启动重试）")
    log.info(f"202611270006 post_check 通过：{_TABLE} 在位")


MIGRATION = {
    "version": "202611270006",
    "name": "issue4913-run-id-registry-table",
    "kind": "safe",
    "fn": _ensure_run_id_registry_table,
    "domains": ("runtime",),
    "post_check": _verify_run_id_registry_table,
}
