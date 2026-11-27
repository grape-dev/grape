"""user_feedback 客户端上下文三列（迁移 202611270005，Issue #4588）。

`POST /api/feedback` 此前只收 category/title/description 等文本字段，宿主插件已经发送的
`client_channel` / `client_version` 被 Pydantic 静默丢弃；管理端只能靠 description 文本
猜渠道/版本/系统（该文本还会被 converter 截到 2000 字符）。本迁移给 `user_feedback`
补三列，让渠道/插件版本/系统可筛选、可聚合：

- ``client_channel``：反馈渠道（dsh / aishell）；
- ``plugin_version``：插件版本（宿主 ``client_version`` 为别名）；
- ``client_os``：系统类型（windows / macos / linux，服务端把 win32/darwin 归一）。

为什么单独一条注册式迁移（同 #3731 / #3773 的部署缺口）
------------------------------------------------------
`user_feedback` 的增量列历来登记在
`src/domains/mgmt/migrations_ddl.py::ALTERS_USER_FEEDBACK_COLUMNS`，而该常量只被
`src/api/db_setup.py::_migrate_tables()`（**冻结老轨**）消费：

- 存量库的 ``grape_t_schema_migrations`` 早已被 legacy-stamp 盖帽（202610300001），
  启动时老轨整段不执行 → 三列永远不建；
- 而 `submit_feedback` 的 INSERT 与 `list_feedback` 的 SELECT 一旦同步写入这三列，
  读/写侧第一轮就是 ``1054 Unknown column``（反馈提交直接失败）。

因此本组列的口径统一到注册式迁移 ``202611270005``（kind=safe + post_check），
``ALTERS_USER_FEEDBACK_COLUMNS`` 不再追加这三行。

列类型用 `VARCHAR ... NOT NULL DEFAULT ''` 而不是 `TEXT DEFAULT ''`：MySQL 8.0.13
之前 TEXT 不支持字面量 DEFAULT（1101），且本仓实测 `TEXT NOT NULL DEFAULT ''` 会落地成
`text NOT NULL DEFAULT NULL`（strict 下不给值的 INSERT 直接 1364）；这三列都是短码，
32/64 字符足够（同 `repo_vcs_health_columns.py:34` 的既有做法）。

幂等：``_ensure_column`` 先探列（PRAGMA table_info / information_schema），可重复执行。
失败语义：补列失败要抛出（执行器约定「抛错=不盖章，下次启动重试」），``post_check``
断言三列在位才盖章（Issue #3648）——否则列没建成、版本号却被盖死，线上表现为
读写侧 1054 且只能等人工发现。

归属：``user_feedback`` 归 mgmt（configs/table_ownership.json），补列 SQL 住本域
migrations 下（跨域守卫 P0-2）；注册由 ``src/api/db_setup.py`` 引导器做
（``register_migration``）。``domains=("mgmt",)``：三库拓扑下由 mgmt 域进程执行。
"""
from __future__ import annotations

from typing import Any

TABLE = "user_feedback"

#: (列名, DDL)。VARCHAR 而非 TEXT：见模块 docstring（MySQL 1101 / 1364）。
COLUMNS = (
    ("client_channel", "VARCHAR(32) NOT NULL DEFAULT ''"),
    ("plugin_version", "VARCHAR(64) NOT NULL DEFAULT ''"),
    ("client_os", "VARCHAR(32) NOT NULL DEFAULT ''"),
)


def _columns_of(c, table: str) -> list:
    """当前表的列名（探列单一入口；MySQL 由 kernel mysql_compat 翻译）。"""
    from src.kernel.ddl_safety import table_columns

    return table_columns(c, table)


def add_feedback_client_context_columns(conn: Any = None) -> None:
    """幂等补 ``user_feedback`` 三列（存量库首跑/重跑都安全）。"""
    from src.api import db_setup as ds
    from src.kernel.session_manager import db, db_lock

    target = conn if conn is not None else db
    with db_lock:
        c = target.cursor()
        # 三库边界：表不在本库 / 在本库是只读视图 → 跳过不盖章，由 mgmt 库收敛。
        if not ds._table_present(c, TABLE) or not ds._is_base_table(c, TABLE):
            raise ds._NonOwnerObject(
                f"{TABLE} 不在本库或是视图（非 owner 域），"
                f"客户端上下文三列由 mgmt 库补齐")
        for col, ddl in COLUMNS:
            # strict + raise_on_guard：`_ensure_column` 在被域归属守卫跳过时只记
            # 人工清单并正常返回，而执行器约定「fn 正常返回=盖章」——列没建成却把
            # 版本号盖死，下次启动不再重试（2026-11-18 事故同型）。
            ds._ensure_column(c, TABLE, col, ddl, allow_copy=True,
                              strict=True, raise_on_guard=True)
        target.commit()


def verify_feedback_client_context_columns(conn: Any = None) -> None:
    """后置校验：三列在位才盖章；缺任意一列抛错（不盖章，下次启动重试）。"""
    from src.kernel.config import log
    from src.kernel.session_manager import db

    target = conn if conn is not None else db
    cols = set(_columns_of(target.cursor(), TABLE))
    missing = [col for col, _ddl in COLUMNS if col not in cols]
    if missing:
        raise RuntimeError(
            f"202611270005 post_check 未收敛：{TABLE} 缺列 {missing}"
            f"（不盖章，下次启动重试）")
    log.info(f"202611270005 post_check 通过：{TABLE} 客户端上下文三列在位")


MIGRATION = {
    "version": "202611270005",
    "name": "issue4588-user-feedback-client-context-columns",
    "kind": "safe",
    "fn": add_feedback_client_context_columns,
    "domains": ("mgmt",),
    "post_check": verify_feedback_client_context_columns,
}
