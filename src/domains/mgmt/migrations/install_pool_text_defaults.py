"""安装机池 TEXT 默认值回填（migration 202612170001）。

202612070004 建表时的翻译形态在 MySQL 上把 TEXT 字面量 DEFAULT 剥除、NOT NULL 保留，
列因此「既无默认值、又不允许 NULL」——`routes/install.py` 省略这些列的 INSERT 在严格
模式报 1364（Issue #6679「添加安装机」500）。新装库由两表 DDL 经现行翻译
（`mysql_compat.text_default_mode`）建出，列自带默认值；存量库表已在，
`CREATE TABLE IF NOT EXISTS` 是 no-op，只有这条迁移能把默认值补回去。

幂等：列已有默认值即跳过。列集合直接取自源 DDL（`schema_ddl` 两表 DDL 是默认值的唯一
真源，不在此复述字面量），表/列缺失交给 202612070004 的 post_check。

服务端不支持 TEXT 默认值时（MySQL < 8.0.13 / MariaDB < 10.2.1，
`mysql_compat.text_default_mode` 的 strip 形态）无法回填，跳过并告警：该形态下省略列的
INSERT 由 `routes/install.py` 显式补列兜底。
"""
from __future__ import annotations

import re

from src.domains.mgmt.migrations.install_pool_tables import HOSTS_TABLE, RECORDS_TABLE
from src.domains.mgmt.schema_ddl import _INSTALL_HOSTS_DDL, _INSTALL_RECORDS_DDL

#: TEXT 族列的字面量/数字默认值（括号表达式默认值如 CAST(NOW() AS CHAR) 不在此列：
#: 它们不经剥除，翻译后仍带默认值）
_TEXT_DEFAULT_COLUMN_RE = re.compile(
    r"^\s*([`\"\w]+)\s+(?:TEXT|MEDIUMTEXT|LONGTEXT)\b[^,\n]*?\bDEFAULT\s+"
    r"(?:'((?:[^'\\]|\\.)*)'|(-?\d+))",
    re.I | re.M,
)

#: (表, DDL) —— 两表的默认值按各自 DDL 逐列解析
TABLE_DDLS = ((HOSTS_TABLE, _INSTALL_HOSTS_DDL), (RECORDS_TABLE, _INSTALL_RECORDS_DDL))


def text_default_columns() -> list:
    """源 DDL 中「TEXT 族列 + 字面量/数字默认值」的 (表, 列, 默认值) 清单。"""
    out = []
    for table, ddl in TABLE_DDLS:
        for m in _TEXT_DEFAULT_COLUMN_RE.finditer(ddl):
            column = m.group(1).strip("`\"")
            value = m.group(2) if m.group(2) is not None else m.group(3)
            out.append((table, column, value))
    return out


def _text_default_clause(value: str) -> "str | None":
    """列默认值子句（含 DEFAULT 关键字，按服务端形态）；None = 服务端不支持 TEXT 默认值。"""
    from src.kernel.mysql_compat import _TEXT_DEFAULT_EXPRESSION, text_default_mode, text_default_supported

    if not text_default_supported():
        return None
    return f" DEFAULT ('{value}')" if text_default_mode() == _TEXT_DEFAULT_EXPRESSION else f" DEFAULT '{value}'"


def restore_missing_text_defaults(cursor) -> list:
    """按源 DDL 回填两表缺失的 TEXT 列默认值，返回回填的 `表.列`（幂等）。

    只处理「NOT NULL 且 COLUMN_DEFAULT 为 NULL」的列；已有默认值/列不存在即跳过。
    游标可以是 compat 游标，也可以是裸 pymysql 游标（`table_info_rows` 会回退
    information_schema）。
    """
    from src.kernel.config import log
    from src.kernel.ddl_safety import table_info_rows

    restored = []
    for table, column, value in text_default_columns():
        by_name = {row[1]: row for row in (table_info_rows(cursor, table) or [])}
        row = by_name.get(column)
        if row is None:
            continue
        not_null, current_default, col_type = row[3], row[4], row[2]
        if not not_null or current_default is not None:
            continue
        clause = _text_default_clause(value)
        if clause is None:
            log.warning(
                f"install-pool TEXT defaults: server cannot hold TEXT defaults "
                f"({table}.{column} left bare; INSERT must provide the column)")
            continue
        # MySQL 8.0.46 实测：TEXT 列上 `ALTER COLUMN ... SET DEFAULT (...)` 报 1101，
        # MODIFY 重述完整定义才生效 —— 类型取 information_schema 的 COLUMN_TYPE 原值，
        # 只补 DEFAULT，不弱化 NOT NULL。列无字符集修饰，沿用表默认。
        cursor.execute(f"ALTER TABLE {table} MODIFY {column} {col_type} NOT NULL{clause}")
        restored.append(f"{table}.{column}")
    return restored


def ensure_install_pool_text_defaults() -> None:
    """存量库回填两表 TEXT NOT NULL 列的默认值（owner 域 = mgmt）。"""
    from src.kernel.config import log
    from src.kernel.ddl_safety import default_mysql_backend
    from src.kernel.session_manager import db, db_lock

    try:
        from src.kernel import table_ownership as _own
        if _own.should_skip(HOSTS_TABLE) or _own.should_skip(RECORDS_TABLE):
            log.info("[DDL_SKIP] install-pool TEXT defaults: owned by mgmt, skipped in this domain")
            return
    except Exception as _e:  # noqa: BLE001 - ownership list unavailable: treat as own-domain
        log.warning(f"table_ownership unavailable, treating install-pool tables as own-domain: {_e}")

    if not default_mysql_backend():
        # SQLite 建表即落默认值，列不可能「有 NOT NULL 却无默认值」，无需回填
        log.info("install-pool TEXT defaults: sqlite backend, nothing to backfill")
        return

    with db_lock:
        restored = restore_missing_text_defaults(db.cursor())
        db.commit()
    if restored:
        log.info(f"install-pool TEXT defaults backfilled: {', '.join(restored)}")


def verify_install_pool_text_defaults(conn=None) -> None:
    """Post-check：源 DDL 有默认值的 NOT NULL 列必须都带默认值，否则不盖章。"""
    from src.kernel.ddl_safety import default_mysql_backend, warn_missing_declared_defaults
    from src.kernel.mysql_compat import text_default_supported
    from src.kernel.session_manager import db

    if not default_mysql_backend() or not text_default_supported():
        return

    bare = []
    c = (db if conn is None else conn).cursor()
    for table, ddl in TABLE_DDLS:
        bare.extend(f"{table}.{col}" for col in warn_missing_declared_defaults(
            c, table, ddl, remediation="迁移 202612170001 回填默认值"))
    if bare:
        raise RuntimeError(
            f"install-pool TEXT columns still without default: {bare} "
            f"(post-check failed; not stamped, retried next startup)")