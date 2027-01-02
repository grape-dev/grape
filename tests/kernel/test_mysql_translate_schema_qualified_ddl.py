"""统一 Schema 拓扑下的 DDL 必须照样翻译成 MySQL 方言。

`table()` 在 MySQL 统一 Schema 拓扑下会把表名限定成 `<schema>.<table>`，
`_create_tables()` 于是执行 `CREATE TABLE grape_mgmt.<table> (...)` 这种带前缀的
语句。而 `_translate_create_table` 的表名匹配只认 `[`"\\w]+`，带 `.` 的限定名匹配
不上，函数直接原样返回 —— SQLite 方言整段漏到 MySQL：

    AUTOINCREMENT           → MySQL 语法错误 1064
    TEXT UNIQUE             → 1170（TEXT 做键必须给长度）
    TEXT NOT NULL DEFAULT '' → 1101（TEXT 不能有默认值）

结果是 MySQL 后端连自己的表都建不出来，只能退回 SQLite。
"""
import pytest

from src.kernel.mysql_compat import translate_sql

_MGMT = "grape_mgmt"


def _ddl(table: str) -> str:
    return (
        "\nCREATE TABLE IF NOT EXISTS " + table + " (\n"
        "    id            INTEGER PRIMARY KEY AUTOINCREMENT,\n"
        "    username      TEXT UNIQUE NOT NULL,\n"
        "    password_hash TEXT NOT NULL DEFAULT '',\n"
        "    created_at    TEXT DEFAULT (datetime('now'))\n"
        ")"
    )


@pytest.mark.parametrize("table", [f"{_MGMT}.admin_accounts", "admin_accounts"])
def test_create_table_is_translated_with_or_without_schema_prefix(table):
    out = translate_sql(_ddl(table))

    assert "AUTOINCREMENT" not in out.upper()
    assert "AUTO_INCREMENT PRIMARY KEY" in out.upper()
    assert "TEXT UNIQUE" not in out.upper()
    assert "VARCHAR(191) UNIQUE" in out.upper()
    assert "ENGINE=InnoDB" in out
    assert table in out


def test_schema_prefix_survives_translation():
    out = translate_sql(_ddl(f"{_MGMT}.admin_accounts"))
    assert f"CREATE TABLE IF NOT EXISTS {_MGMT}.admin_accounts (" in out


def test_pragma_column_probe_is_schema_qualified(monkeypatch):
    """列探测必须跟写入走同一个 schema，否则探测恒空、ALTER 重复执行。

    `PRAGMA table_info(agent_runtimes)` 的补表名只写在 sqlite 分支里，MySQL 统一
    Schema 拓扑下 PRAGMA 原样透传，探测落到连接默认库（`grape_mgmt`），而表在
    `grape_runtime`——查不到列，调用方每次都执行 ADD COLUMN，第二次撞 1060。
    """
    monkeypatch.setenv("DEVOPS_DB_BACKEND", "mysql")
    monkeypatch.setenv("GRAPE_SCHEMA_MODE", "1")
    from src.kernel import db as kdb

    assert kdb.qualify_sql("PRAGMA table_info(agent_runtimes)") == (
        "PRAGMA table_info(grape_runtime.agent_runtimes)")
    assert kdb.qualify_sql("PRAGMA index_list(agent_runtimes)") == (
        "PRAGMA index_list(grape_runtime.agent_runtimes)")


def test_pragma_column_probe_keeps_sqlite_prefix(monkeypatch):
    monkeypatch.setenv("DEVOPS_DB_BACKEND", "sqlite")
    monkeypatch.setenv("GRAPE_SCHEMA_MODE", "1")
    from src.kernel import db as kdb

    assert kdb.qualify_sql("PRAGMA table_info(agent_runtimes)") == (
        "PRAGMA table_info(rt_agent_runtimes)")
