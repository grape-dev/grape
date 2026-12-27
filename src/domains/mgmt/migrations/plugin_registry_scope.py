from __future__ import annotations

TABLE = "grape_t_plugin_registry"
TMP_TABLE = "grape_t_plugin_registry_scope_tmp"
BAK_TABLE = "grape_t_plugin_registry_scope_bak"

MIGRATION_VERSION = "202612040006"

COLUMNS = (
    ("scope", "VARCHAR(16) NOT NULL DEFAULT 'org'"),
    ("owner_id", "VARCHAR(191) NOT NULL DEFAULT ''"),
)

_REBUILD_DDL = f"""
CREATE TABLE {TMP_TABLE} (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    scope       VARCHAR(16) NOT NULL DEFAULT 'org',
    owner_id    VARCHAR(191) NOT NULL DEFAULT '',
    version     TEXT DEFAULT '1.0.0',
    display_name TEXT DEFAULT '',
    description TEXT DEFAULT '',
    author      TEXT DEFAULT '',
    credentials_json TEXT DEFAULT '[]',
    bundled_skills_json TEXT DEFAULT '[]',
    status      TEXT DEFAULT 'installed',
    source      TEXT DEFAULT 'market',
    created_at  TEXT DEFAULT (datetime('now')),
    updated_at  TEXT DEFAULT (datetime('now')),
    UNIQUE (name, scope, owner_id)
)
"""

_COPY_COLUMNS = (
    "id", "name", "scope", "owner_id", "version", "display_name", "description",
    "author", "credentials_json", "bundled_skills_json", "status", "source",
    "created_at", "updated_at",
)
_COPY_SQL = (
    f"INSERT INTO {TMP_TABLE} ({', '.join(_COPY_COLUMNS)}) "
    f"SELECT {', '.join(_COPY_COLUMNS)} FROM {TABLE}"
)


def _columns_of(c) -> set:
    from src.kernel.ddl_safety import table_columns

    return set(table_columns(c, TABLE))


def _index_columns_sqlite(c) -> list[tuple[str, ...]]:
    out: list[tuple[str, ...]] = []
    for row in c.execute(f"PRAGMA index_list({TABLE})").fetchall():
        if not row[2]:
            continue
        cols = tuple(r[2] for r in c.execute(f"PRAGMA index_info({row[1]})").fetchall())
        out.append(cols)
    return out


def _index_columns_mysql(c) -> list[tuple[str, ...]]:
    rows = c.execute(
        "SELECT INDEX_NAME, COLUMN_NAME FROM information_schema.STATISTICS "
        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = ? AND NON_UNIQUE = 0 "
        "ORDER BY INDEX_NAME, SEQ_IN_INDEX",
        (TABLE,),
    ).fetchall()
    grouped: dict[str, list[str]] = {}
    for index_name, column_name in rows:
        if index_name == "PRIMARY":
            continue
        grouped.setdefault(index_name, []).append(column_name)
    return [tuple(cols) for cols in grouped.values()]


def _unique_key_columns(c) -> list[tuple[str, ...]]:
    from src.api import db_setup as ds

    if ds._mysql_backend():
        return _index_columns_mysql(c)
    return _index_columns_sqlite(c)


def _unique_key_expects(c, expected: tuple[str, ...]) -> bool:
    return expected in _unique_key_columns(c)


def _table_rows(c, table: str) -> int:
    return c.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def _assert_owner_base_table(c) -> None:
    from src.api import db_setup as ds

    if not ds._table_present(c, TABLE) or not ds._is_base_table(c, TABLE):
        raise ds._NonOwnerObject(
            f"{TABLE} 不在本库或是视图（非 owner 域），归属三档由 mgmt 库补齐")


def _backfill_org_scope(c) -> None:
    c.execute(
        f"UPDATE {TABLE} SET scope='org' "
        "WHERE scope IS NULL OR TRIM(scope)=''")
    c.execute(
        f"UPDATE {TABLE} SET owner_id='' WHERE owner_id IS NULL")


def add_plugin_registry_scope(conn=None) -> None:
    from src.api import db_setup as ds
    from src.kernel.session_manager import db, db_lock

    target = conn if conn is not None else db
    with db_lock:
        c = target.cursor()
        _assert_owner_base_table(c)
        for col, ddl in COLUMNS:
            ds._ensure_column(c, TABLE, col, ddl, strict=True, raise_on_guard=True)
        _backfill_org_scope(c)
        target.commit()
        if _unique_key_expects(c, ("name", "scope", "owner_id")):
            return
        if ds._table_present(c, TMP_TABLE):
            if not ds._destructive_ddl(c, f"DROP TABLE IF EXISTS {TMP_TABLE}",
                                       kind_hint="cleanup"):
                raise RuntimeError(f"{MIGRATION_VERSION} 被 cleanup 门槛拦截（不盖章）")
        c.execute(_REBUILD_DDL)
        c.execute(_COPY_SQL)
        n_old = _table_rows(c, TABLE)
        n_new = _table_rows(c, TMP_TABLE)
        if n_old != n_new:
            raise RuntimeError(
                f"{MIGRATION_VERSION} 搬数不守恒 old={n_old} new={n_new}（不盖章，下次重试）")
        target.commit()
        if ds._mysql_backend():
            if not ds._destructive_ddl(
                    c, f"RENAME TABLE {TABLE} TO {BAK_TABLE}, {TMP_TABLE} TO {TABLE}",
                    kind_hint="cleanup"):
                raise RuntimeError(f"{MIGRATION_VERSION} 被 cleanup 门槛拦截（不盖章）")
        else:
            for src, dst in ((TABLE, BAK_TABLE), (TMP_TABLE, TABLE)):
                if not ds._destructive_ddl(
                        c, f"ALTER TABLE {src} RENAME TO {dst}", kind_hint="cleanup"):
                    raise RuntimeError(f"{MIGRATION_VERSION} 被 cleanup 门槛拦截（不盖章）")
                if ds._table_present(c, src) or not ds._table_present(c, dst):
                    raise RuntimeError(
                        f"{MIGRATION_VERSION} 交换未生效：{src} → {dst}（半交换态，不盖章）")
        target.commit()
        if not _unique_key_expects(c, ("name", "scope", "owner_id")):
            raise RuntimeError(
                f"{MIGRATION_VERSION} 交换后唯一键仍非 (name,scope,owner_id)："
                f"{_unique_key_columns(c)}（不盖章，下次重试）")
        try:
            if not ds._destructive_ddl(c, f"DROP TABLE {BAK_TABLE}", kind_hint="cleanup"):
                raise RuntimeError("cleanup 门槛拦截")
            target.commit()
        except Exception as e:
            from src.kernel.config import log
            log.warning(f"{MIGRATION_VERSION}: 备份表 {BAK_TABLE} 未删除（数据安全）: {e}")


def verify_plugin_registry_scope(conn=None) -> None:
    from src.kernel.session_manager import db

    target = conn if conn is not None else db
    c = target.cursor()
    _assert_owner_base_table(c)
    missing = [col for col, _ddl in COLUMNS if col not in _columns_of(c)]
    if missing:
        raise RuntimeError(
            f"{MIGRATION_VERSION} post_check 未收敛：{TABLE} 缺列 {missing}（不盖章，下次启动重试）")
    if not _unique_key_expects(c, ("name", "scope", "owner_id")):
        raise RuntimeError(
            f"{MIGRATION_VERSION} post_check 未收敛：{TABLE} 唯一键非 (name,scope,owner_id) "
            f"（实际 {_unique_key_columns(c)}，不盖章）")


