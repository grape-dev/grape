from __future__ import annotations

from typing import Any

from src.domains.mgmt.scene_market_detail_schema import (
    COMMENT_INDEXES,
    COMMENT_TABLE,
    SEQ_COLUMN,
    ensure_scene_comment_table,
)

VERSION = "202612140004"


def create_scene_comment_table(conn: Any = None) -> None:
    from src.kernel.session_manager import db, db_lock

    target = conn if conn is not None else db
    with db_lock:
        ensure_scene_comment_table(target.cursor())
        target.commit()


def _index_list(c) -> dict:
    try:
        rows = c.execute(f"PRAGMA index_list({COMMENT_TABLE})").fetchall() or []
    except Exception:
        return {}
    return {str(r[1]): r for r in rows}


def _index_columns(c, name: str) -> list:
    try:
        rows = c.execute(f"PRAGMA index_info({name})").fetchall() or []
    except Exception:
        return []
    return [str(r[2]) for r in rows]


def verify_scene_comment_table(conn: Any = None) -> None:
    from src.api import db_setup as ds
    from src.kernel.config import log
    from src.kernel.ddl_safety import table_columns
    from src.kernel.session_manager import db

    target = conn if conn is not None else db
    c = target.cursor()
    if not ds._table_present(c, COMMENT_TABLE):
        raise RuntimeError(
            f"{VERSION} post_check 未收敛，缺表: {COMMENT_TABLE}（不盖章，下次启动重试）")
    if SEQ_COLUMN not in table_columns(c, COMMENT_TABLE):
        raise RuntimeError(
            f"{VERSION} post_check 未收敛，缺列: "
            f"{COMMENT_TABLE}.{SEQ_COLUMN}（不盖章，下次启动重试）")
    indexes = _index_list(c)
    expected = ["scene_id", SEQ_COLUMN]
    for name, want_unique in COMMENT_INDEXES.items():
        row = indexes.get(name)
        if row is None:
            raise RuntimeError(
                f"{VERSION} post_check 未收敛，缺索引: {name}（不盖章，下次启动重试）")
        cols = _index_columns(c, name)
        if cols != expected:
            raise RuntimeError(
                f"{VERSION} post_check 未收敛，索引 {name} 列为 {cols}，"
                f"期望 {expected}（不盖章，下次启动重试）")
        if want_unique and not int(row[2]):
            raise RuntimeError(
                f"{VERSION} post_check 未收敛，索引 {name} 不是唯一索引"
                "（不盖章，下次启动重试）")
    log.info(f"{VERSION} post_check 通过：评论表、插入序键与序索引在位")


MIGRATION = {
    "version": VERSION,
    "name": "scene-comment-seq-index",
    "kind": "safe",
    "fn": create_scene_comment_table,
    "domains": ("mgmt",),
    "post_check": verify_scene_comment_table,
}
