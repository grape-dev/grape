"""011 迁移脚本在 MySQL 三库（按域单库裸表）拓扑下的 schema 改写回归。

MySQL 未显式设置 GRAPE_SCHEMA_MODE 时默认开启 schema 改写：脚本 SQL 中反引号内的裸表名
会被 qualify_sql 改成 ``grape_mgmt.xxx`` / ``grape_runtime.xxx`` 字面表名，而生产三库是
每域一个库、库内裸表 → 1146。下面的模拟连接在 execute 前过真实 qualify_sql，复现该改写与
1146，覆盖拓扑探测自动切裸表模式、以及两类连接错误的明确失败。
"""
from __future__ import annotations

import importlib.util
import os
import pathlib
import re

import pytest

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
_LEGACY_ENVELOPE = "derived-12345678:AAAA:BBBB"
_TASK_ENVELOPE = "enc:v1:derived:AAAA:BBBB"
_SCHEMA_TABLES = [
    ("grape_mgmt", "user_credentials", ["id", "config_json"]),
    ("grape_runtime", "agent_tasks", ["id", "env_extra"]),
]


def _migration_module():
    path = _REPO_ROOT / "scripts/migrations/011_rewrap_derived_credential_envelopes.py"
    spec = importlib.util.spec_from_file_location("mig011_mysql_topology", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _FakeMySQL1146(Exception):
    """模拟 pymysql.err.ProgrammingError(1146, "Table 'db.qualified_name' doesn't exist")。"""

    def __init__(self, table: str):
        super().__init__(1146, f"Table '{table}' doesn't exist")


class _FakeMySQLCursor:
    def __init__(self, conn):
        self._conn = conn
        self._rows = []
        self.rowcount = -1

    def execute(self, sql, params=None):
        from src.kernel.db import qualify_sql

        qualified = qualify_sql(sql)
        self._conn.executed.append(qualified)
        self._rows = self._conn._handle(qualified, params)
        return self

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None


class _FakeMySQL:
    """当前库裸表 + grape_* schema 表的元数据与数据；execute 入口与 MySQLCompatCursor 同样过 qualify_sql。"""

    def __init__(self, database, bare_tables=None, schema_tables=None, rows=None):
        self.database = database
        self.bare_tables = {t: list(cols) for t, cols in (bare_tables or {}).items()}
        self.schema_tables = list(schema_tables or [])
        self.rows = dict(rows or {})
        self.executed = []

    def cursor(self):
        return _FakeMySQLCursor(self)

    def commit(self):
        pass

    def _handle(self, sql, params):
        if sql.strip().upper() == "SELECT DATABASE()":
            return [(self.database,)]
        if sql.strip() == "SELECT %s":
            return [(1,)]
        qualified = re.search(r"grape_(?:mgmt|runtime|insight)\.[\w`]+", sql)
        if qualified:
            table = qualified.group(0).strip("`")
            raise _FakeMySQL1146(f"{self.database}.{table}")
        if "information_schema.tables" in sql:
            from src.kernel.db import SCHEMAS

            params = list(params or ())
            wanted_schemas = {p for p in params if p in SCHEMAS}
            wanted_tables = {p for p in params if p not in SCHEMAS}
            if "table_schema IN" in sql:
                return [(s, t) for s, t, _cols in self.schema_tables
                        if s in wanted_schemas and t in wanted_tables]
            return [(self.database, t) for t in self.bare_tables if t in wanted_tables]
        if "information_schema.columns" in sql:
            table = (params or (None,))[0]
            return [(col,) for col in self.bare_tables.get(table, [])]
        m = re.search(r"SELECT DISTINCT (?:BINARY )?`([^`]+)` FROM `([^`]+)`", sql)
        if m:
            col, table = m.group(1), m.group(2)
            return [(v,) for v in self.rows.get((table, col), [])]
        raise AssertionError(f"unexpected SQL: {sql}")


@pytest.fixture(autouse=True)
def _mysql_env(monkeypatch):
    """用例内固定 MySQL 方言且未设 GRAPE_SCHEMA_MODE；脚本写回的环境变量结束后清除。"""
    monkeypatch.setenv("DEVOPS_DB_BACKEND", "mysql")
    saved_schema_mode = os.environ.get("GRAPE_SCHEMA_MODE")
    monkeypatch.delenv("GRAPE_SCHEMA_MODE", raising=False)
    try:
        yield
    finally:
        if saved_schema_mode is None:
            os.environ.pop("GRAPE_SCHEMA_MODE", None)
        else:
            os.environ["GRAPE_SCHEMA_MODE"] = saved_schema_mode


def _bare_runtime_conn():
    return _FakeMySQL(
        "sample_prod_db",
        bare_tables={
            "user_credentials": ["id", "config_json"],
            "agent_tasks": ["id", "env_extra"],
        },
        rows={
            ("user_credentials", "config_json"): [_LEGACY_ENVELOPE, "not-an-envelope"],
            ("agent_tasks", "env_extra"): [_TASK_ENVELOPE, "plain-env"],
        },
    )


def _schema_topology_conn():
    return _FakeMySQL("grape_prod", schema_tables=_SCHEMA_TABLES)


def test_bare_topology_switches_to_bare_tables_before_scanning():
    mod = _migration_module()
    conn = _bare_runtime_conn()
    from src.kernel.db import schema_mode_enabled

    assert schema_mode_enabled() is True
    # 未探测时 schema 模式默认开启：反引号内的 user_credentials 被改写成 grape_mgmt.*，复现 1146
    with pytest.raises(_FakeMySQL1146) as exc:
        mod._scan(conn, "user_credentials", "config_json", "%s")
    assert exc.value.args[0] == 1146
    assert "grape_mgmt.user_credentials" in exc.value.args[1]
    assert any("grape_mgmt." in sql for sql in conn.executed)

    conn.executed.clear()
    assert mod._probe_mysql_topology(conn) == "bare"
    assert os.environ["GRAPE_SCHEMA_MODE"] == "0"
    assert schema_mode_enabled() is False

    conn.executed.clear()
    assert mod._existing(conn, "user_credentials", ["id", "config_json", "missing"]) == [
        "id", "config_json"]
    assert mod._scan(conn, "user_credentials", "config_json", "%s") == [_LEGACY_ENVELOPE]
    assert mod._scan(conn, "agent_tasks", "env_extra", "%s") == [_TASK_ENVELOPE]
    # 探测后 _existing/_scan 执行的 SQL 必须全是裸表名（任何 schema 限定都会再次 1146）
    assert conn.executed
    assert all("grape_mgmt." not in sql and "grape_runtime." not in sql
               for sql in conn.executed)
    assert any("FROM `user_credentials`" in sql for sql in conn.executed)


def test_schema_topology_raises_actionable_error_without_data_queries():
    mod = _migration_module()
    conn = _schema_topology_conn()

    with pytest.raises(RuntimeError) as exc:
        mod._probe_mysql_topology(conn)

    msg = str(exc.value)
    assert "schema" in msg and "裸表" in msg
    assert "grape_mgmt" in msg and "grape_runtime" in msg
    assert "grape_prod" in msg
    assert "GRAPE_SCHEMA_MODE" not in os.environ
    # 拒绝发生在任何表数据查询 / information_schema.columns 之前
    assert not any("information_schema.columns" in sql or "SELECT DISTINCT" in sql
                   for sql in conn.executed)


def test_database_without_manifest_tables_raises_instead_of_noop():
    mod = _migration_module()
    conn = _FakeMySQL("grape_wrong_db")

    with pytest.raises(RuntimeError) as exc:
        mod._probe_mysql_topology(conn)

    msg = str(exc.value)
    assert "grape_wrong_db" in msg and "裸表" in msg
    assert "不会按「无需变更」放行" in msg
    assert "GRAPE_SCHEMA_MODE" not in os.environ
    assert not any("information_schema.columns" in sql or "SELECT DISTINCT" in sql
                   for sql in conn.executed)


def test_main_returns_2_for_rejected_topology(monkeypatch, capsys):
    mod = _migration_module()
    import src.kernel.session_manager as sm

    monkeypatch.setattr(mod, "_preflight", lambda: "")
    cases = [
        (_schema_topology_conn(), ("schema 模式", "grape_prod")),
        (_FakeMySQL("grape_wrong_db"), ("grape_wrong_db", "不会按「无需变更」放行")),
    ]
    for conn, needles in cases:
        monkeypatch.setattr(sm, "db", conn)
        assert mod.main(["--dry-run"]) == 2
        captured = capsys.readouterr()
        assert "数据库拓扑检查失败" in captured.err
        for needle in needles:
            assert needle in captured.err
        assert "命中派生/dev" not in captured.out
        assert not any("information_schema.columns" in sql or "SELECT DISTINCT" in sql
                       for sql in conn.executed)

def test_scan_keyed_rows_mysql_aggregates_pk_and_filters_non_envelope(monkeypatch):
    """MySQL 方言扫描：多行按旧值聚合主键，非历史信封/普通 JSON 不进入 pk_map。"""
    mod = _migration_module()

    class _Cur:
        def __init__(self, rows):
            self._batches = [list(rows)]
        def execute(self, sql, params=None):
            return self
        def fetchmany(self, size):
            return self._batches.pop(0) if self._batches else []
        def fetchall(self):
            return []

    class _Conn:
        def __init__(self, rows):
            self.rows = rows
        def cursor(self):
            return _Cur(self.rows)

    monkeypatch.setattr(mod, "_table_primary_key", lambda _conn, _table, _ph: "id")
    rows = [
        (1, b"derived-12345678:AAAA:BBBB"),
        (2, b"plain"),
        (3, b"derived-12345678:AAAA:BBBB"),
        (4, b"dev:AAAA:BBBB"),
        (5, b'{"note":"derived-12345678:AAAA:BBBB"}'),
    ]
    got = mod._scan_keyed_rows(_Conn(rows), "agent_tasks", "env_extra", "%s")
    assert got is not None
    pk_col, values, pk_map = got
    assert pk_col == "id"
    assert values == ["derived-12345678:AAAA:BBBB", "dev:AAAA:BBBB"]
    assert pk_map["derived-12345678:AAAA:BBBB"] == [1, 3]
    assert pk_map["dev:AAAA:BBBB"] == [4]

    json_rows = [
        (7, b'{"token":"derived-12345678:AAAA:BBBB"}'),
        (8, b'{"token":"plain"}'),
    ]
    got_json = mod._scan_keyed_rows(
        _Conn(json_rows), "oauth_states", "data_json", "%s", json_column=True)
    assert got_json is not None
    _, j_values, j_map = got_json
    assert j_values == ['{"token":"derived-12345678:AAAA:BBBB"}']
    assert j_map[j_values[0]] == [7]


def test_update_ready_rows_groups_by_pk_and_dialect(monkeypatch):
    """CS1-14/CS8-03：apply 按单列主键分组参数更新；无主键回退值匹配；保留方言与计数断言。"""
    mod = _migration_module()
    calls = []

    class _Cur:
        rowcount = 0
        def execute(self, sql, params):
            # 模拟 MySQL 驱动逐条 execute 才返回该条真实 rowcount
            calls.append(tuple(params))
            self.rowcount = 1
        def executemany(self, sql, params):
            raise AssertionError("MySQL 批量更新应逐条 execute 累计真实 rowcount")

    class _Conn:
        ph = "%s"
        def cursor(self):
            return _Cur()

    monkeypatch.setattr(mod, "_ph", lambda c: c.ph)
    rows = [
        ("agent_tasks", "env_extra", "old1", "new1", 0, 0, "id", [1, 2]),
        ("user_credentials", "config_json", "old2", "new2", 0, 0, None, []),
    ]
    changed = mod._update_ready_rows(_Conn(), rows)
    assert changed == 3
    assert calls == [("new1", 1, "old1"), ("new1", 2, "old1"), ("new2", "old2")]
    # 不用 stub 覆盖 _update_sql：直接验证 MySQL/SQLite 方言与主键/无主键分支
    mysql_pk_sql = mod._update_sql("agent_tasks", "env_extra", "id", "%s")
    mysql_nopk_sql = mod._update_sql("user_credentials", "config_json", None, "%s")
    sqlite_pk_sql = mod._update_sql("agent_tasks", "env_extra", "id", "?")
    assert "BINARY" in mysql_pk_sql and "BINARY" in mysql_nopk_sql
    assert "BINARY" not in sqlite_pk_sql
    assert "%s" in mysql_pk_sql and "?" in sqlite_pk_sql
    assert "WHERE `id`=%s" in mysql_pk_sql
    assert mod._execute_update_batch(_Cur(), mysql_pk_sql, [("n", 1, "o"), ("n", 2, "o")], "%s") == 2


def test_rollback_mysql_dialect_restores_rows_in_batches(monkeypatch):
    """CS8-02/CS4-16/CS4-17：MySQL 回滚按键集分页读取并按 row_pk+新值恢复。"""
    mod = _migration_module()
    table = {"1": "k1:new1", "2": "k1:new2"}
    backup = [
        ("bak-uuid-1", 1, "agent_tasks", "env_extra", "1", "k1:new1", "derived-12345678:old1"),
        ("bak-uuid-2", 2, "agent_tasks", "env_extra", "2", "k1:new2", "derived-12345678:old2"),
    ]
    write_calls = []

    class _Cur:
        def __init__(self):
            self._rows = []
            self.rowcount = 0

        def execute(self, sql, params=None):
            if "FROM `grape_t_rewrap_011_bak_" in sql:
                last_seq, last_seq_eq, last_id, limit = params
                assert last_seq == last_seq_eq
                self._rows = [
                    r for r in backup
                    if r[1] > last_seq or (r[1] == last_seq and r[0] > last_id)
                ][:limit]
            else:
                old_val, row_pk, new_val = params
                write_calls.append(tuple(params))
                if table.get(str(row_pk)) == new_val:
                    table[str(row_pk)] = old_val
                    self.rowcount = 1
                else:
                    self.rowcount = 0
            return self

        def fetchall(self):
            return list(self._rows)

        def close(self):
            pass

    class _Conn:
        def cursor(self):
            return _Cur()

        def commit(self):
            pass

    monkeypatch.setattr(mod, "_ph", lambda _conn: "%s")
    monkeypatch.setattr(mod, "_table_primary_key", lambda _conn, _table, _ph: "id")
    monkeypatch.setattr(mod, "_existing", lambda _conn, _t, cols: list(cols))
    out = mod._rollback_from_backup(
        _Conn(), "grape_t_rewrap_011_bak_20261220T000000Z_1", batch_size=1)
    assert out["processed"] == 2 and out["restored"] == 2 and out["batches"] == 2
    assert table == {"1": "derived-12345678:old1", "2": "derived-12345678:old2"}
    assert write_calls == [
        ("derived-12345678:old1", "1", "k1:new1"),
        ("derived-12345678:old2", "2", "k1:new2"),
    ]
