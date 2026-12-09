"""grape_accounts.nickname_override 列（迁移 202612090001，Issue #6416）。

登录回流把 GitCode 昵称同步进 ``grape_accounts.nickname``；用户在个人资料页手动
编辑昵称后，后续登录不得再被覆盖。本列记录「昵称已被手动接管」：

- 0：跟随自动同步（默认，存量账号与新建账号同值）；
- 1：手动编辑过，登录同步跳过。

手动提交空串视为放弃自定义，写回 0，下一次登录恢复跟随 GitCode。

为什么是注册式迁移：``grape_accounts`` 的增量列不能登记进
``src/domains/mgmt/migrations_ddl.py::ALTERS_*``（只被冻结老轨消费），存量库
（已盖 legacy-stamp）启动时不会执行到，读写侧即 1054 Unknown column。

幂等：``_ensure_column`` 先探列再 ALTER，可重复执行。失败语义：补列失败抛出，
执行器不盖章，下次启动重试；``post_check`` 断言列在位才盖章，避免「列没建成却
把版本号盖死」。

归属：``grape_accounts`` 归 mgmt（configs/table_ownership.json），SQL 住本域
``migrations/``；注册由 ``src/api/db_setup.py`` 的 ``register_migration`` 做。
``domains=("mgmt",)``：三库拓扑下由 mgmt 域进程执行。
"""
from __future__ import annotations

from typing import Any

TABLE = "grape_accounts"
COLUMN = "nickname_override"
#: INTEGER + 非空默认 0：MySQL 8.0 可走 ALGORITHM=INSTANT，不锁表。
COLUMN_DDL = "INTEGER NOT NULL DEFAULT 0"


def _columns_of(c, table: str) -> list:
    """当前表的列名（探列单一入口；MySQL 由 kernel mysql_compat 翻译）。"""
    from src.kernel.ddl_safety import table_columns

    return table_columns(c, table)


def add_nickname_override_column(conn: Any = None) -> None:
    """幂等补 ``grape_accounts.nickname_override``（首跑/重跑都安全）。"""
    from src.api import db_setup as ds
    from src.kernel.session_manager import db, db_lock

    target = conn if conn is not None else db
    with db_lock:
        c = target.cursor()
        # 三库边界：表不在本库 / 在本库是只读视图 → 本域不盖章，由 mgmt 库收敛。
        if not ds._table_present(c, TABLE) or not ds._is_base_table(c, TABLE):
            raise ds._NonOwnerObject(
                f"{TABLE} 不在本库或是视图（非 owner 域），"
                f"{COLUMN} 列由 mgmt 库补齐")
        # strict + raise_on_guard：域归属守卫跳过时 ``_ensure_column`` 默认只记
        # 人工清单并正常返回，而执行器约定「fn 正常返回=盖章」——列没建成却把
        # 版本号盖死，下次启动不再重试。
        ds._ensure_column(c, TABLE, COLUMN, COLUMN_DDL,
                          strict=True, raise_on_guard=True)
        target.commit()


def verify_nickname_override_column(conn: Any = None) -> None:
    """后置校验：列在位才盖章；缺列即抛错（下次启动重试）。"""
    from src.kernel.config import log
    from src.kernel.session_manager import db

    target = conn if conn is not None else db
    if COLUMN not in _columns_of(target.cursor(), TABLE):
        raise RuntimeError(
            f"202612090001 post_check 未收敛：{TABLE} 缺列 {COLUMN}"
            f"（不盖章，下次启动重试）")
    log.info(f"202612090001 post_check 通过：{TABLE}.{COLUMN} 在位")


MIGRATION = {
    "version": "202612090001",
    "name": "issue6416-grape-accounts-nickname-override",
    "kind": "safe",
    "fn": add_nickname_override_column,
    "domains": ("mgmt",),
    "post_check": verify_nickname_override_column,
}