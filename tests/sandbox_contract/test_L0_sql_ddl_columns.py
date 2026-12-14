"""L0：沙箱控制面表 SQL 引用列 ↔ canonical DDL 一致性守卫（Issue #6783）。

``grape_t_sandbox_templates`` 切换到 ``provider_id`` 后，mgmt/public 两条常量
SELECT 与 schema_ddl 的 CREATE TABLE 曾各自残留已删的 ``provider`` 列：SQL 在执行期
抛 ``no such column``，DDL 则让空库建出与运行时预期不一致的表。同形态残留在
``grape_t_engine_sandbox_config.sandbox_provider`` 上也存在过，故守卫按
``_SANDBOX_CONTROL_TABLES`` 全表覆盖，而非只看模板表。

纯文件/纯内存，不 import 业务模块、不碰数据库文件，CI 恒跑。
"""
from __future__ import annotations

import ast
import os
import sqlite3

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DB_SETUP = os.path.join(ROOT, "src", "api", "db_setup.py")
SCHEMA_DDL = os.path.join(ROOT, "src", "domains", "mgmt", "schema_ddl.py")
MGMT_PUBLIC = os.path.join(ROOT, "src", "domains", "mgmt", "public", "__init__.py")
TEMPLATES_TABLE = "grape_t_sandbox_templates"

_NON_COLUMN_PREFIXES = ("UNIQUE", "FOREIGN", "PRIMARY", "CHECK", "CONSTRAINT")


def _parse(path: str) -> ast.Module:
    with open(path, encoding="utf-8") as f:
        return ast.parse(f.read())


def _const_str(node) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _table_ddls(path: str, var_name: str) -> dict[str, str]:
    """取 (table_name, ddl) 二元组常量列表 → {table_name: ddl}。"""
    for node in _parse(path).body:
        if not isinstance(node, (ast.Assign, ast.AnnAssign)):
            continue
        target = node.target if isinstance(node, ast.AnnAssign) else node.targets[0]
        if not (isinstance(target, ast.Name) and target.id == var_name):
            continue
        if not isinstance(node.value, (ast.List, ast.Tuple)):
            continue
        out: dict[str, str] = {}
        for elt in node.value.elts:
            if isinstance(elt, ast.Tuple) and len(elt.elts) >= 2:
                name = _const_str(elt.elts[0])
                ddl = _const_str(elt.elts[1])
                if name and ddl:
                    out[name] = ddl
        return out
    raise AssertionError(f"{path}:{var_name} 未找到")


def _columns(ddl: str) -> list[str]:
    body = ddl[ddl.index("(") + 1:ddl.rindex(")")]
    cols: list[str] = []
    for raw in body.splitlines():
        line = raw.strip()
        if not line or line.startswith("--"):
            continue
        if line.upper().startswith(_NON_COLUMN_PREFIXES):
            continue
        cols.append(line.split()[0].strip(","))
    return cols


def _drift(canon: dict[str, str], schema: dict[str, str]) -> list[str]:
    problems: list[str] = []
    for name, schema_ddl in schema.items():
        canon_ddl = canon.get(name)
        if canon_ddl is None:
            problems.append(f"{name}: schema_ddl 有表、canonical 无表")
            continue
        if _columns(canon_ddl) != _columns(schema_ddl):
            problems.append(
                f"{name}: canonical={_columns(canon_ddl)} "
                f"schema_ddl={_columns(schema_ddl)}")
    return problems


def _canonical_tables() -> dict[str, str]:
    return _table_ddls(DB_SETUP, "_SANDBOX_CONTROL_TABLES")


def _schema_ddl_tables() -> dict[str, str]:
    return _table_ddls(SCHEMA_DDL, "SANDBOX_CONFIG_DDL")


def _sql_literal(node) -> str | None:
    """取 SQL 字面量：纯常量原样返回；f-string 拼接常量片段，动态段折成 ``?``。"""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        parts: list[str] = []
        for value in node.values:
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                parts.append(value.value)
            else:
                parts.append("?")
        return "".join(parts)
    return None


def _control_sqls(tables) -> list[str]:
    """mgmt/public 里所有命中控制面表的 execute/executemany SQL（含 f-string 形态）。"""
    sqls: list[str] = []
    for node in ast.walk(_parse(MGMT_PUBLIC)):
        if not isinstance(node, ast.Call):
            continue
        if not (isinstance(node.func, ast.Attribute)
                and node.func.attr in ("execute", "executemany")):
            continue
        if not node.args:
            continue
        sql = _sql_literal(node.args[0])
        if sql and any(table in sql for table in tables):
            sqls.append(sql)
    return sqls


def _compile_against_canonical(sql: str, tables: dict[str, str]) -> None:
    """在 canonical 建出的内存库上编译 SQL；引用已删列时 SQLite 抛 OperationalError。"""
    conn = sqlite3.connect(":memory:")
    try:
        for ddl in tables.values():
            conn.execute(ddl)
        probe = sql.replace("%s", "?")
        conn.execute("EXPLAIN " + probe, tuple([None] * probe.count("?")))
    finally:
        conn.close()


def test_schema_ddl_sandbox_tables_match_canonical_columns():
    """schema_ddl 与 db_setup 共享的沙箱表列集必须逐项一致（含列序）。"""
    problems = _drift(_canonical_tables(), _schema_ddl_tables())
    assert problems == [], "schema_ddl 与 canonical 列集漂移:\n" + "\n".join(problems)


def test_template_table_has_provider_id_not_provider():
    """空库按 schema_ddl 建表后 PRAGMA 列集含 provider_id、不含 provider。"""
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute(_schema_ddl_tables()[TEMPLATES_TABLE])
        cols = [row[1] for row in conn.execute(f"PRAGMA table_info({TEMPLATES_TABLE})")]
    finally:
        conn.close()
    assert "provider_id" in cols
    assert "provider" not in cols
    assert "template_uid" in cols


def test_public_control_table_sql_compiles_against_canonical():
    """mgmt/public 所有引用控制面表的 SQL 都能在 canonical 表上编译通过。"""
    tables = _canonical_tables()
    sqls = _control_sqls(tables)
    assert sqls, "未在 mgmt/public 找到引用控制面表的 SQL——发现链异常"
    problems = []
    for sql in sqls:
        try:
            _compile_against_canonical(sql, tables)
        except sqlite3.OperationalError as e:
            problems.append(f"{e}\nSQL: {sql}")
    assert problems == [], "SQL 引用了 canonical 表不存在的列:\n" + "\n".join(problems)


def test_guard_detects_artificial_column_drift():
    """人为把 provider 列放回 schema_ddl 必须被 _drift 检出（守卫可失败的证据）。"""
    canon = {TEMPLATES_TABLE: "CREATE TABLE t (\n id TEXT PRIMARY KEY,\n provider_id TEXT NOT NULL\n)"}
    schema = {TEMPLATES_TABLE: "CREATE TABLE t (\n id TEXT PRIMARY KEY,\n provider TEXT NOT NULL\n)"}
    assert _drift(canon, schema)


def test_guard_reads_fstring_sql_and_flags_missing_column():
    """f-string 拼接的动态 SQL 也要被收集并可在 canonical 上证伪（守卫盲区回归）。"""
    node = ast.parse(
        'c.execute(f"SELECT gone FROM grape_t_engine_sandbox_config WHERE id IN ({ph})", (1,))'
    ).body[0].value
    sql = _sql_literal(node.args[0])
    assert sql == "SELECT gone FROM grape_t_engine_sandbox_config WHERE id IN (?)"
    try:
        _compile_against_canonical(sql, _canonical_tables())
    except sqlite3.OperationalError:
        return
    raise AssertionError("引用不存在列的 f-string SQL 未被检出")