"""user_credentials 凭据健康列（迁移 202612110001，Issue #6677）。

上游 401/403 是「这份推送凭据还能不能用」的唯一权威证据，但此前只写进当次任务
的错误文本，没有落库，也没有字段承载。本迁移给存量库补三列（新装库由
``src/domains/mgmt/user/db.py::_CREDENTIALS_DDL`` 直接带列）：

- ``health``：凭据级健康状态（``valid`` / ``expired`` / ``denied`` / 空=未知）；
- ``health_reason``：可读原因（不回写令牌本体）；
- ``checked_at``：最近一次使用/校验结论时间。

列全部可空、存量行不回填：空值语义=未知，读取侧据此保守展示，不猜测 ``valid``。
归属：``user_credentials`` 归 mgmt 域，补列 SQL 住本域 migrations；注册由
``src/api/db_setup.py`` 的 ``register_migration`` 做，本模块只导出实现。
"""
from __future__ import annotations

import logging
from typing import Any

log = logging.getLogger(__name__)

TABLE = "user_credentials"

#: (列名, 列定义)。可空是刻意的：存量行不回填，读取侧按「未知」处理。
COLUMNS = (
    ("health", "VARCHAR(32)"),
    ("health_reason", "VARCHAR(255)"),
    ("checked_at", "VARCHAR(40)"),
)


def add_credential_health_columns(conn: Any = None) -> None:
    """幂等补列（缺列才 ALTER；重复执行零改动）。"""
    from src.api import db_setup as ds

    target = conn if conn is not None else ds.db
    with ds.db_lock:
        c = target.cursor()
        if not ds._table_present(c, TABLE) or not ds._is_base_table(c, TABLE):
            raise ds._NonOwnerObject(
                f"{TABLE} 不在本库或是视图（非 owner 域），健康列由 mgmt 库补齐")
        for col, ddl in COLUMNS:
            ds._ensure_column(c, TABLE, col, ddl, strict=True, raise_on_guard=True)
        target.commit()


def verify_credential_health_columns(conn: Any = None) -> None:
    """后置校验：三列齐全才盖章；缺任意一列抛错（不盖章，下次启动重试）。"""
    from src.api import db_setup as ds

    target = conn if conn is not None else ds.db
    cols = {r[1] for r in target.cursor().execute(f"PRAGMA table_info({TABLE})").fetchall()}
    missing = [col for col, _ddl in COLUMNS if col not in cols]
    if missing:
        raise RuntimeError(
            f"202612110001 post_check 未收敛：{TABLE} 缺列 {missing}（不盖章，下次启动重试）")
    log.info(f"202612110001 post_check 通过：{TABLE} 凭据健康列在位")


MIGRATION = {
    "version": "202612110001",
    "name": "issue6677-user-credential-health-columns",
    "kind": "safe",
    "fn": add_credential_health_columns,
    "domains": ("mgmt",),
    "post_check": verify_credential_health_columns,
}
