from __future__ import annotations

#: skill 技能分类列（Issue #2761/#3648）：列迁移（本模块）、分类收敛后置校验
#: （skill_category_collapse）、启动期总校验（db_setup.verify_migration_targets）
#: 共用同一份清单，避免三处漂移。
SKILL_CLASSIFICATION_COLUMNS = ("cat_l1_id", "cat_l2_id")


def _column_exists(cur, table: str, column: str) -> bool:
    rows = cur.execute(f"PRAGMA table_info({table})").fetchall()
    return any(r[1] == column for r in rows)


def _ensure_column(cur, table: str, column: str, ddl: str) -> None:
    if _column_exists(cur, table, column):
        return
    cur.execute(f"ALTER TABLE {table} ADD COLUMN `{column}` {ddl}")


def verify_skill_classification_columns(conn=None) -> list:
    if conn is None:
        from src.kernel.session_manager import db as conn
    cur = conn.cursor()
    rows = cur.execute("PRAGMA table_info(skill)").fetchall()
    if not rows:
        raise RuntimeError(
            "skill 表不存在（分类列后置校验失败；不盖章，下次启动重试）")
    cols = {r[1] for r in rows}
    missing = [col for col in SKILL_CLASSIFICATION_COLUMNS if col not in cols]
    if missing:
        raise RuntimeError(
            f"skill 缺分类列 {missing}（列迁移未真正到位；不盖章，下次启动重试）")
    return list(SKILL_CLASSIFICATION_COLUMNS)


def ensure_skill_detail_schema() -> None:
    from src.domains.runtime.schema_ddl import (
        _SKILL_VERSION_DDL, _SKILL_FILE_DDL, _SKILL_COMMENT_DDL,
    )
    from src.kernel.session_manager import db, db_lock

    with db_lock:
        c = db.cursor()
        _ensure_column(c, "skill", "summary", "TEXT DEFAULT ''")
        _ensure_column(c, "skill", "download_count", "INTEGER DEFAULT 0")
        for _name, _ddl in (("grape_t_skill_version", _SKILL_VERSION_DDL),
                            ("grape_t_skill_file", _SKILL_FILE_DDL),
                            ("grape_t_skill_comment", _SKILL_COMMENT_DDL)):
            c.execute(_ddl)
        db.commit()


def backfill_official_skill_versions() -> None:
    from src.kernel.id_gen import uuid7_str
    from src.kernel.session_manager import db, db_lock
    from src.kernel.config import log

    with db_lock:
        c = db.cursor()
        try:
            rows = c.execute(
                "SELECT s.id, s.created_at FROM skill s "
                "WHERE s.scope='official' AND s.is_active=1 "
                "AND NOT EXISTS (SELECT 1 FROM grape_t_skill_version v WHERE v.skill_id=s.id)"
            ).fetchall()
        except Exception as exc:  # noqa: BLE001 - 表不存在时由 1301 schema 迁移负责
            log.warning(f"202611181302 official version backfill skipped: {exc}")
            return
        for sid, created_at in rows or []:
            try:
                c.execute(
                    "INSERT INTO grape_t_skill_version "
                    "(id, skill_id, version, change_note, uploaded_at, uploaded_by) "
                    "VALUES (?,?,?,?,?,?)",
                    (uuid7_str(), int(sid), "1.0.0", "存量官方技能版本补录",
                     created_at or "", "system"))
            except Exception as exc:  # noqa: BLE001 - 单行失败不阻断
                log.warning(f"202611181302 version row failed for skill {sid}: {exc}")
        db.commit()


def add_skill_intro_override() -> None:
    from src.kernel.session_manager import db, db_lock

    with db_lock:
        c = db.cursor()
        _ensure_column(c, "skill", "intro_override", "TEXT DEFAULT ''")
        db.commit()


MIGRATION_SCHEMA = {
    "version": "202611181301",
    "name": "issue3168-skill-detail-schema",
    "kind": "safe",
    "fn": ensure_skill_detail_schema,
    "domains": ("runtime",),
}

MIGRATION_BACKFILL = {
    "version": "202611181302",
    "name": "issue3168-official-skill-version-backfill",
    "kind": "backfill",
    "fn": backfill_official_skill_versions,
    "domains": ("runtime",),
}

MIGRATION_INTRO_OVERRIDE = {
    "version": "202611181303",
    "name": "skill-intro-override-schema",
    "kind": "safe",
    "fn": add_skill_intro_override,
    "domains": ("runtime",),
}

def add_skill_custom_vars() -> None:
    from src.kernel.session_manager import db, db_lock

    with db_lock:
        c = db.cursor()
        _ensure_column(c, "skill", "custom_vars", "TEXT DEFAULT ''")
        db.commit()


MIGRATION_CUSTOM_VARS = {
    "version": "202612070001",
    "name": "skill-custom-vars-schema",
    "kind": "safe",
    "fn": add_skill_custom_vars,
    "domains": ("runtime",),
}
