"""场景市场改版：场景介绍 / 赞踩 / 实践 / 留言（迁移 202612100003，Issue #6577）。

存量库补列与建表：

- ``scene_market.intro_override``：场景介绍 JSON（空=未生成）；
- ``scene_market.dislike_count``：踩计数（赞沿用 ``like_count``）；
- ``scene_likes.value``：1=赞 / -1=踩，存量行默认 1 即点赞；
- 建 ``grape_t_scene_practice`` / ``grape_t_scene_wish``。

新装库由 ``schema_ddl._SCENE_MARKET_DDL`` / ``_SCENE_LIKES_DDL`` 与新表 DDL
直接带列，本迁移只服务已盖 legacy-stamp 的存量库。``_ensure_column`` 与
``CREATE TABLE IF NOT EXISTS`` 均幂等，重跑安全；``post_check`` 列/表在位才盖章。
"""
from __future__ import annotations

from typing import Any

from src.domains.mgmt.scene_market_detail_schema import (
    PRACTICE_TABLE,
    WISH_TABLE,
    ensure_scene_market_detail_tables,
)

INTRO_COLUMN = "intro_override"
INTRO_COLUMN_DDL = "TEXT"
DISLIKE_COLUMN = "dislike_count"
DISLIKE_COLUMN_DDL = "INTEGER NOT NULL DEFAULT 0"
LIKE_VALUE_COLUMN = "value"
LIKE_VALUE_COLUMN_DDL = "INTEGER NOT NULL DEFAULT 1"


def _columns_of(c, table: str) -> list:
    from src.kernel.ddl_safety import table_columns

    return table_columns(c, table)


def migrate_scene_market_detail(conn: Any = None) -> None:
    """幂等补列 + 建表（首跑/重跑都安全）。"""
    from src.api import db_setup as ds
    from src.kernel.session_manager import db, db_lock

    target = conn if conn is not None else db
    with db_lock:
        c = target.cursor()
        ds._ensure_column(c, "scene_market", INTRO_COLUMN, INTRO_COLUMN_DDL,
                          strict=True, raise_on_guard=True)
        ds._ensure_column(c, "scene_market", DISLIKE_COLUMN, DISLIKE_COLUMN_DDL,
                          strict=True, raise_on_guard=True)
        ds._ensure_column(c, "scene_likes", LIKE_VALUE_COLUMN, LIKE_VALUE_COLUMN_DDL,
                          strict=True, raise_on_guard=True)
        ensure_scene_market_detail_tables(c)
        target.commit()


def verify_scene_market_detail(conn: Any = None) -> None:
    """后置校验：列与表全部在位才盖章，缺一即抛错（下次启动重试）。"""
    from src.api import db_setup as ds
    from src.kernel.config import log
    from src.kernel.session_manager import db

    target = conn if conn is not None else db
    c = target.cursor()
    missing = []
    if INTRO_COLUMN not in _columns_of(c, "scene_market"):
        missing.append(f"scene_market.{INTRO_COLUMN}")
    if DISLIKE_COLUMN not in _columns_of(c, "scene_market"):
        missing.append(f"scene_market.{DISLIKE_COLUMN}")
    if LIKE_VALUE_COLUMN not in _columns_of(c, "scene_likes"):
        missing.append(f"scene_likes.{LIKE_VALUE_COLUMN}")
    for table in (PRACTICE_TABLE, WISH_TABLE):
        if not ds._table_present(c, table):
            missing.append(table)
    if missing:
        raise RuntimeError(
            f"202612100003 post_check 未收敛，缺: {', '.join(missing)}"
            f"（不盖章，下次启动重试）")
    log.info("202612100003 post_check 通过：场景市场改版列/表在位")


MIGRATION = {
    "version": "202612100003",
    "name": "scene-market-intro-practice-reactions",
    "kind": "safe",
    "fn": migrate_scene_market_detail,
    "domains": ("mgmt",),
    "post_check": verify_scene_market_detail,
}
