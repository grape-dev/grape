"""P2-9 回归：mgmt 库不得创建/保留 runtime 归属表（空影表裸读返回 0 行）。

实测（2026-12-22，grape_devlatest_mgmt）：
- ``runtime_credentials`` 是 0 行 BASE TABLE，真实数据在 grape_devlatest_runtime（11 行）；
- ``agent_tasks`` / ``task_messages`` / ``events`` / ``issue`` 等同样是 runtime 归属的
  0 行 BASE TABLE；``agent_runtimes`` 还留有 1 行（非空副本）。
裸 SQL 读影子表成功返回 0 行/旧数据且不报错，会被当成「没配置/数据丢了」。

本文件锁定三件事：
1. 建表守卫：mgmt 域下 ``_owned_skip`` 跳过全部已知 runtime 归属表，
   ``_create_tables()`` 不会把 runtime DDL 发到 mgmt 库（单库/SQLite 仍可建全量）；
2. 保留守卫：启动自检 ``_check_foreign_table_shadowing`` 扫描本库 BASE TABLE，发现
   别域影子表即 ERROR，且绝不执行 DROP（非空副本可能是真源）；
3. 干净 mgmt 库不误报，非 MySQL / 判不出域时 no-op。
"""
import contextlib
import inspect
import logging
import re

from src.api import db_setup
from src.kernel import table_ownership

# 审计点名的已知 runtime 归属表（至少扫描这些名字）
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
    """把进程伪装成三库模式下的 mgmt（守卫按 DEVOPS_DB_NAME/角色判定）。"""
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
    """最小假连接：information_schema 里只报 BASE TABLE；遇到 DROP 即记录。"""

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


# --------------------------------------------------------------------- 建表守卫

def test_known_runtime_tables_are_registered_and_guarded_in_mgmt(monkeypatch):
    """已知 runtime 表在 _NEW_TABLES 里；mgmt 域下逐张被守卫跳过。"""
    _mgmt_env(monkeypatch)
    table_ownership.reload_manifest()

    assert table_ownership.current_domain() == "mgmt"
    assert table_ownership.guard_enabled() is True
    registered = {name for name, _ddl in db_setup._NEW_TABLES}
    for table in _KNOWN_RUNTIME_TABLES:
        assert table in registered, f"{table} 不在首跑建表清单，测试需更新"
        assert table_ownership.owner_of(table) == "runtime"
        assert db_setup._owned_skip(table, "create table") is True
    # mgmt 自己的表不得被误跳过
    assert db_setup._owned_skip("admin_accounts", "create table") is False


def test_all_runtime_owned_new_tables_are_skipped_in_mgmt(monkeypatch):
    """不是只挡点名表：清单里所有 owner=runtime 的首跑表都跳过。"""
    _mgmt_env(monkeypatch)
    table_ownership.reload_manifest()

    runtime_owned = [name for name, _ddl in db_setup._NEW_TABLES
                     if table_ownership.owner_of(name) == "runtime"]
    assert "runtime_credentials" in runtime_owned
    missed = [name for name in runtime_owned if not db_setup._owned_skip(name)]
    assert missed == [], f"mgmt 库会创建 runtime 表: {missed}"


def test_create_tables_does_not_emit_runtime_ddl_in_mgmt(monkeypatch):
    """行为级：跑真实 _create_tables()，mgmt 只发自己的 DDL，不发 runtime 的。"""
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


# --------------------------------------------------------------------- 保留守卫

def test_shadow_guard_flags_runtime_base_tables_without_dropping(monkeypatch, caplog):
    """mgmt 库已存在 runtime 影子表 → ERROR 暴露全部点名表，且绝不 DROP。"""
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
    """库里只有 mgmt 自己的表 → 不误报。"""
    monkeypatch.setattr(db_setup, "_mysql_backend", lambda: True)
    conn = _ShadowConn({"admin_accounts", "managed_repos", "grape_accounts"})
    monkeypatch.setattr(db_setup, "db", conn)

    with caplog.at_level(logging.ERROR):
        flagged = db_setup._check_foreign_table_shadowing()

    assert flagged == []
    assert not [r for r in caplog.records if "TABLE_SHADOW_GUARD" in r.getMessage()]


def test_shadow_guard_noop_on_non_mysql(monkeypatch):
    """SQLite/单库：不启用该自检（不碰 information_schema）。"""
    monkeypatch.setattr(db_setup, "_mysql_backend", lambda: False)
    assert db_setup._foreign_table_shadows() == []
    assert db_setup._check_foreign_table_shadowing() == []


def test_shadow_guard_noop_when_db_name_has_no_domain(monkeypatch):
    """库名判不出域（共享单库）→ no-op，零噪音。"""
    monkeypatch.setattr(db_setup, "_mysql_backend", lambda: True)
    conn = _ShadowConn({"runtime_credentials"}, dbname="grape_devlatest")
    monkeypatch.setattr(db_setup, "db", conn)
    assert db_setup._foreign_table_shadows() == []


def test_init_database_wires_shadow_guard():
    """启动路径必须调用自检（否则影子表再次被静默保留）。"""
    assert "_check_foreign_table_shadowing()" in inspect.getsource(db_setup.init_database)
