from __future__ import annotations

import logging
from typing import Any

log = logging.getLogger(__name__)

TABLE = "audit_logs"


class _AuditWidthMigration:
    NAME = ""
    WIDTHS: dict[str, tuple[int, str]] = {}

    def __call__(self, conn: Any = None) -> dict:
        from src.api import db_setup as _ds

        target = _ds.db if conn is None else conn
        cursor = target.cursor()
        if (not _ds._table_present(cursor, TABLE)
                or not _ds._is_base_table(cursor, TABLE)):
            raise _ds._NonOwnerObject(
                "audit_logs 不在本库或是视图（非 owner 域），列宽由 mgmt 库收敛")

        mysql = _ds._mysql_backend()
        stats = {"engine": "mysql" if mysql else "sqlite",
                 "before": {}, "after": {}, "altered": False}
        if not mysql:
            stats["after"] = {col: width for col, (width, _ddl) in self.WIDTHS.items()}
            target.commit()
            return stats

        for col, (width, definition) in self.WIDTHS.items():
            row = cursor.execute(
                "SELECT CHARACTER_MAXIMUM_LENGTH FROM information_schema.columns "
                "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s AND COLUMN_NAME=%s",
                (TABLE, col)).fetchone()
            before = int(row[0] or 0) if row else 0
            stats["before"][col] = before
            if before == 0 or before >= width:
                stats["after"][col] = before
                continue
            ddl = f"ALTER TABLE {TABLE} MODIFY COLUMN {col} {definition}"
            if not _ds._destructive_ddl(cursor, ddl, kind_hint="cleanup"):
                raise RuntimeError(
                    f"{ddl} 被 cleanup 门槛拦截，迁移不盖章（下版本重试）")
            row = cursor.execute(
                "SELECT CHARACTER_MAXIMUM_LENGTH FROM information_schema.columns "
                "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s AND COLUMN_NAME=%s",
                (TABLE, col)).fetchone()
            after = int(row[0] or 0) if row else 0
            stats["after"][col] = after
            if after < width:
                raise RuntimeError(
                    f"audit_logs.{col} 列宽复查失败：当前 {after}，期望 >= {width}")
            stats["altered"] = True
        target.commit()
        if stats["altered"]:
            log.info(
                "audit_logs %s widths: before=%s after=%s",
                self.NAME, stats["before"], stats["after"])
        return stats


class AuditSensitiveWidthMigration(_AuditWidthMigration):
    NAME = "audit-encrypted-field-widths"
    WIDTHS = {
        "ip": (255, "VARCHAR(255) DEFAULT ''"),
        "target_id": (512, "VARCHAR(512) DEFAULT ''"),
    }


class AuditOperatorWidthMigration(_AuditWidthMigration):
    NAME = "audit-operator-id-width"
    WIDTHS = {
        "operator_id": (512, "VARCHAR(512) NOT NULL DEFAULT '0'"),
    }


def migrate_audit_sensitive_width(conn: Any = None) -> dict:
    return AuditSensitiveWidthMigration()(conn)


def migrate_audit_operator_width(conn: Any = None) -> dict:
    return AuditOperatorWidthMigration()(conn)
