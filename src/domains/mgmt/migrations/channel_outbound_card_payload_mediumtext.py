from __future__ import annotations

from contextlib import nullcontext

from src.kernel.config import log

TABLE = "grape_t_channel_outbound_card"
COLUMN = "payload"
TARGET_TYPES = ("mediumtext", "longtext")
MIGRATION_VERSION = "202611250002"
MIGRATION_NAME = "issue4339-channel-outbound-card-payload-mediumtext"

_PROBE_SQL = (
    "SELECT DATA_TYPE FROM information_schema.columns "
    "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s AND COLUMN_NAME=%s")


def _db_setup():
    from src.api import db_setup

    return db_setup


def _current_type(cursor) -> str:
    row = cursor.execute(_PROBE_SQL, (TABLE, COLUMN)).fetchone()
    if not row:
        raise RuntimeError(
            f"[Issue #4339] {TABLE}.{COLUMN} 列不存在（不在本库或探列失败）"
            "→ 迁移不盖章，下次启动重试")
    return str(row[0] or "").lower()


def migrate_channel_outbound_card_payload_mediumtext(conn=None) -> dict:
    ds = _db_setup()
    active = ds.db if conn is None else conn
    stats = {"backend": "sqlite" if not ds._mysql_backend() else "mysql",
             "before": "", "after": "", "altered": False}
    if stats["backend"] == "sqlite":
        log.info(f"[Issue #4339] SQLite: {TABLE}.{COLUMN} 无长度上限，跳过列类型收敛")
        return stats

    from src.domains.mgmt.migrations_ddl import (
        ALTER_GRAPE_T_CHANNEL_OUTBOUND_CARD__PAYLOAD_MEDIUMTEXT,
    )

    with (ds.db_lock if active is ds.db else nullcontext()):
        cursor = active.cursor()
        if not ds._table_present(cursor, TABLE):
            raise ds._NonOwnerObject(
                f"[Issue #4339] {TABLE} 不在本库（非 owner 域），"
                f"payload 列类型收敛由 mgmt 库执行")
        if not ds._is_base_table(cursor, TABLE):
            raise ds._NonOwnerObject(
                f"[Issue #4339] {TABLE} 在本库是视图（非 owner 域），"
                f"payload 列类型收敛由 mgmt 库执行")

        before = _current_type(cursor)
        stats["before"] = before
        if before in TARGET_TYPES:
            stats["after"] = before
            log.info(f"[Issue #4339] {TABLE}.{COLUMN} 已是 {before}，无需 ALTER")
            return stats

        if not ds._destructive_ddl(
                cursor, ALTER_GRAPE_T_CHANNEL_OUTBOUND_CARD__PAYLOAD_MEDIUMTEXT,
                kind_hint="cleanup", version=MIGRATION_VERSION):
            raise RuntimeError(
                f"[Issue #4339] {ALTER_GRAPE_T_CHANNEL_OUTBOUND_CARD__PAYLOAD_MEDIUMTEXT} "
                "被 cleanup 门槛拦截（meta.min_code_version 落后）→ 迁移不盖章，下版本重试")

        after = _current_type(cursor)
        stats["after"] = after
        if after not in TARGET_TYPES:
            raise RuntimeError(
                f"[Issue #4339] {TABLE}.{COLUMN} ALTER 后仍为 {after or '?'}"
                "（MODIFY COLUMN 未生效 / 无 ALTER 权限）→ 迁移不盖章，下次启动重试")
        active.commit()
        stats["altered"] = True
        log.info(f"[Issue #4339] {TABLE}.{COLUMN} {before} → {after}")
        return stats


def verify_channel_outbound_card_payload_mediumtext(conn=None) -> None:
    ds = _db_setup()
    if not ds._mysql_backend():
        return
    active = ds.db if conn is None else conn
    got = _current_type(active.cursor())
    if got not in TARGET_TYPES:
        raise RuntimeError(
            f"[Issue #4339] post_check 未收敛：{TABLE}.{COLUMN} 仍为 {got or '?'}"
            "（不盖章，下次启动重试）")
    log.info(f"[Issue #4339] post_check 通过：{TABLE}.{COLUMN}={got}")
