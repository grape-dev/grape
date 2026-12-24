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
    conn = sqlite3.connect(":memory:")
    try:
        for ddl in tables.values():
            conn.execute(ddl)
        probe = sql.replace("%s", "?")
        conn.execute("EXPLAIN " + probe, tuple([None] * probe.count("?")))
    finally:
        conn.close()


def test_schema_ddl_sandbox_tables_match_canonical_columns():
    problems = _drift(_canonical_tables(), _schema_ddl_tables())
    assert problems == [], "schema_ddl 与 canonical 列集漂移:\n" + "\n".join(problems)


def test_template_table_has_provider_id_not_provider():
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
    canon = {TEMPLATES_TABLE: "CREATE TABLE t (\n id TEXT PRIMARY KEY,\n provider_id TEXT NOT NULL\n)"}
    schema = {TEMPLATES_TABLE: "CREATE TABLE t (\n id TEXT PRIMARY KEY,\n provider TEXT NOT NULL\n)"}
    assert _drift(canon, schema)


def test_guard_reads_fstring_sql_and_flags_missing_column():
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
