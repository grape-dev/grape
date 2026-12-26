import contextlib
import inspect
import logging
import re

from src.api import db_setup
from src.kernel import table_ownership

_KNOWN_RUNTIME_TABLES = (
    "runtime_credentials",
    "grape_t_runtime_credential_repos",
    "agent_runtimes",
    "agent_tasks",
    "task_messages",
    "events",
    "issue",
)


def _mgmt_env(monkeypatch):
    monkeypatch.setenv("DEVOPS_DB_BACKEND", "mysql")
    monkeypatch.setenv("DEVOPS_DB_NAME", "grape_devlatest_mgmt")
    monkeypatch.setenv("GRAPE_PROCESS_ROLE", "mgmt")
    monkeypatch.setenv("GRAPE_DDL_OWNER_GUARD", "1")
    monkeypatch.delenv("DEVOPS_DB_USER", raising=False)
    monkeypatch.delenv("DEVOPS_DB_PASSWORD", raising=False)
    monkeypatch.delenv("DEVOPS_DB_HOST", raising=False)
    monkeypatch.delenv("DEVOPS_DB_PORT", raising=False)


class _Cur:
    def __init__(self, rows=()):
        self._rows = list(rows)

    def execute(self, *args, **kwargs):
        return self

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class _RecordingDB:
    def __init__(self):
        self.sql: list[str] = []

    def execute(self, sql, params=None):
        self.sql.append(str(sql))
        return _Cur()

    def cursor(self):
        return _Cur()

    def commit(self):
        pass


class _ShadowConn:

    def __init__(self, tables, dbname="grape_devlatest_mgmt", drops=None):
        self.tables = list(tables)
        self.dbname = dbname
        self.drops = drops if drops is not None else []

    def execute(self, sql, params=None):
        s = " ".join(str(sql).split())
        if "DATABASE()" in s:
            return _Cur([(self.dbname,)])
        if "information_schema.TABLES" in s:
            return _Cur([(t,) for t in self.tables])
        if s.upper().startswith("SELECT COUNT(*)"):
            return _Cur([(0,)])
        if s.upper().startswith("DROP TABLE"):
            self.drops.append(s)
            return _Cur([])
        raise AssertionError(f"unexpected sql: {s}")



def test_known_runtime_tables_are_registered_and_guarded_in_mgmt(monkeypatch):
    _mgmt_env(monkeypatch)
    table_ownership.reload_manifest()

    assert table_ownership.current_domain() == "mgmt"
    assert table_ownership.guard_enabled() is True
    registered = {name for name, _ddl in db_setup._NEW_TABLES}
    for table in _KNOWN_RUNTIME_TABLES:
        assert table in registered, f"{table} 不在首跑建表清单，测试需更新"
        assert table_ownership.owner_of(table) == "runtime"
        assert db_setup._owned_skip(table, "create table") is True
    assert db_setup._owned_skip("admin_accounts", "create table") is False


def test_all_runtime_owned_new_tables_are_skipped_in_mgmt(monkeypatch):
    _mgmt_env(monkeypatch)
    table_ownership.reload_manifest()

    runtime_owned = [name for name, _ddl in db_setup._NEW_TABLES
                     if table_ownership.owner_of(name) == "runtime"]
    assert "runtime_credentials" in runtime_owned
    missed = [name for name in runtime_owned if not db_setup._owned_skip(name)]
    assert missed == [], f"mgmt 库会创建 runtime 表: {missed}"


def test_create_tables_does_not_emit_runtime_ddl_in_mgmt(monkeypatch):
    _mgmt_env(monkeypatch)
    fake_db = _RecordingDB()
    monkeypatch.setattr(db_setup, "db", fake_db)
    monkeypatch.setattr(db_setup, "db_lock", contextlib.nullcontext())
    monkeypatch.setattr(db_setup, "_ensure_column", lambda *a, **k: None)
    monkeypatch.setattr(db_setup, "_destructive_ddl", lambda *a, **k: True)
    monkeypatch.setattr(db_setup, "ensure_active_email_index", lambda *a, **k: {})

    from src.domains.runtime.im import engine_wiring
    monkeypatch.setattr(engine_wiring, "ensure_channel_schema", lambda _db: None)
    monkeypatch.setattr(engine_wiring, "ensure_notify_outbox_schema", lambda _db: None)

    db_setup._create_tables()

    created = [s for s in fake_db.sql if "CREATE TABLE" in s.upper()]
    assert created, "mgmt 自己的表仍必须建（守卫不能把整轮建表关掉）"
    for table in _KNOWN_RUNTIME_TABLES:
        pattern = re.compile(
            rf"CREATE TABLE IF NOT EXISTS\s+`?{re.escape(table)}`?\s*\(", re.IGNORECASE)
        assert not any(pattern.search(sql) for sql in created), (
            f"mgmt 库不得创建 runtime 表 {table}")
    assert any("admin_accounts" in sql for sql in created)



def test_shadow_guard_flags_runtime_base_tables_without_dropping(monkeypatch, caplog):
    monkeypatch.setattr(db_setup, "_mysql_backend", lambda: True)
    drops: list[str] = []
    conn = _ShadowConn(_KNOWN_RUNTIME_TABLES, drops=drops)
    monkeypatch.setattr(db_setup, "db", conn)

    with caplog.at_level(logging.ERROR):
        flagged = db_setup._check_foreign_table_shadowing()

    assert set(flagged) == set(_KNOWN_RUNTIME_TABLES)
    assert drops == [], "影子表只发现不删（空副本也走迁移清理，不在此处 DROP）"
    messages = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert any("TABLE_SHADOW_GUARD" in m and "runtime_credentials" in m for m in messages)
    assert any("禁止自动删" in m for m in messages)


def test_shadow_guard_ignores_clean_mgmt_db(monkeypatch, caplog):
    monkeypatch.setattr(db_setup, "_mysql_backend", lambda: True)
    conn = _ShadowConn({"admin_accounts", "managed_repos", "grape_accounts"})
    monkeypatch.setattr(db_setup, "db", conn)

    with caplog.at_level(logging.ERROR):
        flagged = db_setup._check_foreign_table_shadowing()

    assert flagged == []
    assert not [r for r in caplog.records if "TABLE_SHADOW_GUARD" in r.getMessage()]


def test_shadow_guard_noop_on_non_mysql(monkeypatch):
    monkeypatch.setattr(db_setup, "_mysql_backend", lambda: False)
    assert db_setup._foreign_table_shadows() == []
    assert db_setup._check_foreign_table_shadowing() == []


def test_shadow_guard_noop_when_db_name_has_no_domain(monkeypatch):
    monkeypatch.setattr(db_setup, "_mysql_backend", lambda: True)
    conn = _ShadowConn({"runtime_credentials"}, dbname="grape_devlatest")
    monkeypatch.setattr(db_setup, "db", conn)
    assert db_setup._foreign_table_shadows() == []


def test_init_database_wires_shadow_guard():
    assert "_check_foreign_table_shadowing()" in inspect.getsource(db_setup.init_database)
