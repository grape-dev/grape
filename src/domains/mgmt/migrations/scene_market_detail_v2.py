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
