from __future__ import annotations

from contextlib import nullcontext

from src.kernel.config import log

TABLE = "events"
COLUMN = "payload"
#: 目标/更宽类型：已是二者之一即视为收敛（longtext 比 mediumtext 更宽，无需收窄）。
TARGET_TYPES = ("mediumtext", "longtext")
#: 注册迁移版本号（与 src/api/db_setup.py 的 register_migration 字面量一致）。
#: 原为 202611250001，与同批三条迁移撞号（PR #2157 门禁复审 Critical：台账按
#: version 判「已执行」，同号后登记者永久跳过）→ renumber 到 202611250003；
#: 001 保留给 events-cascade-compensation-columns。
MIGRATION_VERSION = "202611250003"
MIGRATION_NAME = "issue4339-events-payload-mediumtext"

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


def migrate_events_payload_mediumtext(conn=None) -> dict:
    ds = _db_setup()
    active = ds.db if conn is None else conn
    stats = {"backend": "sqlite" if not ds._mysql_backend() else "mysql",
             "before": "", "after": "", "altered": False}
    if stats["backend"] == "sqlite":
        # SQLite 无列长语义：口径由 schema_ddl 保证，存量库无需 DDL。
        log.info(f"[Issue #4339] SQLite: {TABLE}.{COLUMN} 无长度上限，跳过列类型收敛")
        return stats

    from src.domains.runtime.migrations_ddl import (
        ALTER_EVENTS__EVENTS_PAYLOAD_MEDIUMTEXT,
    )

    with (ds.db_lock if active is ds.db else nullcontext()):
        cursor = active.cursor()
        if not ds._table_present(cursor, TABLE):
            raise ds._NonOwnerObject(
                f"[Issue #4339] {TABLE} 不在本库（非 owner 域），"
                f"payload 列类型收敛由 runtime 库执行")
        if not ds._is_base_table(cursor, TABLE):
            raise ds._NonOwnerObject(
                f"[Issue #4339] {TABLE} 在本库是视图（非 owner 域），"
                f"payload 列类型收敛由 runtime 库执行")

        before = _current_type(cursor)
        stats["before"] = before
        if before in TARGET_TYPES:
            stats["after"] = before
            log.info(f"[Issue #4339] {TABLE}.{COLUMN} 已是 {before}，无需 ALTER")
            return stats

        if not ds._destructive_ddl(
                cursor, ALTER_EVENTS__EVENTS_PAYLOAD_MEDIUMTEXT,
                kind_hint="cleanup", version=MIGRATION_VERSION):
            raise RuntimeError(
                f"[Issue #4339] {ALTER_EVENTS__EVENTS_PAYLOAD_MEDIUMTEXT} "
                "被 cleanup 门槛拦截（meta.min_code_version 落后）→ 迁移不盖章，下版本重试")

        # 复检：DDL 没报错不等于生效（_destructive_ddl 对非 MDL 异常 fail-open）。
        after = _current_type(cursor)
        stats["after"] = after
        if after not in TARGET_TYPES:
            raise RuntimeError(
                f"[Issue #4339] {TABLE}.{COLUMN} ALTER 后仍为 {after or '?'}"
                "（MODIFY COLUMN 未生效 / 无 ALTER 权限）→ 迁移不盖章，下次启动重试")
        active.commit()
        stats["altered"] = True
        log.info(f"[Issue #4339] {TABLE}.{COLUMN} {before} → {after}（COPY 算法，首次升级锁写整表）")
        return stats


def verify_events_payload_mediumtext(conn=None) -> None:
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