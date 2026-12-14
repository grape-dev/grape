"""Issue #6816：grape_t_channel_health 存量库补 owner_id/last_ok_at（011 迁移 + 盖章收口）。

覆盖验收项：
  - IM 引擎启动链（run_startup_migration → 011）给缺列存量库幂等补列；
  - 补列后 load/upsert 不再 1054，暂停态落库可读回（重开连接仍是 paused）；
  - 011 双后端探列：SQLite PRAGMA / MySQL information_schema；
  - 平台迁移 202612110002：表缺失/视图 → NonOwnerObject（跳过不盖章）；
    域守卫跳过 → raise（拒绝静默盖章）；post_check 表缺失不再静默通过。
"""
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent.parent.parent
sys.path.insert(0, str(ROOT))

from src.domains.runtime.im import engine_wiring  # noqa: E402
from src.domains.runtime.im.channel_health import _COLUMNS  # noqa: E402
from src.domains.runtime.migrations import channel_health_owner_last_ok as plat  # noqa: E402


# ---------------------------------------------------------------- helpers

def _legacy_health_ddl() -> str:
    """Issue #6662 之前的旧表形态：全列但没有 owner_id / last_ok_at。"""
    cols = [c for c in _COLUMNS if c not in ("owner_id", "last_ok_at")]
    body = ",\n".join(f"    {c} TEXT" for c in cols[1:])
    return f"CREATE TABLE grape_t_channel_health (\n    {cols[0]} TEXT PRIMARY KEY,\n{body}\n)"


def _table_columns(path) -> set:
    conn = sqlite3.connect(path)
    try:
        return {r[1] for r in conn.execute(
            "PRAGMA table_info(grape_t_channel_health)").fetchall()}
    finally:
        conn.close()


class _FakeMyCursor:
    """只回答探列/探表；其余语句原样记账（MySQL 分支单测用）。"""

    def __init__(self, columns, table_type="BASE TABLE"):
        self._columns = list(columns)
        self._table_type = table_type
        self.statements = []

    def execute(self, sql, params=None):
        self.statements.append((sql, params))
        return self

    def fetchone(self):
        sql = self.statements[-1][0] if self.statements else ""
        if "information_schema.tables" in sql:
            return (self._table_type,) if self._table_type else None
        return None

    def fetchall(self):
        sql = self.statements[-1][0] if self.statements else ""
        if "information_schema.COLUMNS" in sql:
            return [(c,) for c in self._columns]
        return []

    def close(self):
        pass


class _FakeMyConn:
    def __init__(self, cursor):
        self._cursor = cursor
        self.committed = 0

    def execute(self, sql, params=None):
        if sql.strip().upper().startswith("PRAGMA"):
            raise RuntimeError("PRAGMA is not valid MySQL syntax")
        return self._cursor.execute(sql, params)

    def cursor(self):
        return self._cursor

    def commit(self):
        self.committed += 1

    def close(self):
        pass


def _load_migration_011():
    return engine_wiring._load_migration_011()


# ---------------------------------------------------------------- 011 · IM 引擎启动链

def test_startup_migration_backfills_legacy_columns(tmp_path):
    path = str(tmp_path / "legacy_health.db")
    conn = sqlite3.connect(path)
    conn.execute(_legacy_health_ddl())
    conn.commit()
    conn.close()
    assert "owner_id" not in _table_columns(path)

    engine_wiring.run_startup_migration(path)

    cols = _table_columns(path)
    assert {"owner_id", "last_ok_at"} <= cols
    # 幂等：重复启动不重复 ALTER、不抛错
    engine_wiring.run_startup_migration(path)
    assert _table_columns(path) == cols


def test_startup_migration_failure_is_logged_not_raised(tmp_path, monkeypatch):
    path = str(tmp_path / "legacy_health.db")
    conn = sqlite3.connect(path)
    conn.execute(_legacy_health_ddl())
    conn.commit()
    conn.close()

    mig = _load_migration_011()
    calls = {"n": 0}

    def _boom(conn):
        calls["n"] += 1
        raise RuntimeError("simulated ALTER failure")

    monkeypatch.setattr(mig, "ensure_owner_last_ok_columns", _boom)
    monkeypatch.setattr(engine_wiring, "_load_migration_011", lambda: mig)
    # 失败只告警，不阻断启动链其余迁移
    stats = engine_wiring.run_startup_migration(path)
    assert stats["backfill"] == "moved-to-002_drop_legacy_im"
    assert calls["n"] == 1


def test_011_table_absent_is_noop(tmp_path):
    path = str(tmp_path / "fresh.db")
    conn = sqlite3.connect(path)   # 无表：新库由建表 DDL 直带列，011 不建表
    try:
        assert _load_migration_011().ensure_owner_last_ok_columns(conn) == []
    finally:
        conn.close()


# ---------------------------------------------------------------- 011 · 落库读回（1054 消失）

def test_health_state_persists_after_backfill(tmp_path):
    path = str(tmp_path / "legacy_health.db")
    conn = sqlite3.connect(path)
    conn.execute(_legacy_health_ddl())
    conn.commit()
    conn.close()
    engine_wiring.run_startup_migration(path)

    from src.domains.runtime.im.channel_health import ChannelHealthStore

    store = ChannelHealthStore(conn_factory=lambda: sqlite3.connect(path))
    states = store.load()                     # 补列前此处恒 1054 → {}
    assert states == {}

    tracker_store = store
    from src.domains.runtime.im.channel_health import ChannelHealthTracker

    clock = {"now": 1_000_000.0}
    tracker = ChannelHealthTracker(store=tracker_store, instance_id="host-1",
                                   clock=lambda: clock["now"])
    tracker.record_pause("inst-1", "wechat", reason="ret=-14",
                         next_retry_at=clock["now"] + 3600)

    # 「重启」：全新 store 连接读回，暂停态必须还在（落库可读回验收项）
    restarted = ChannelHealthStore(conn_factory=lambda: sqlite3.connect(path))
    got = restarted.get("inst-1")
    assert got is not None
    assert got.paused is True
    assert got.last_pause_reason == "ret=-14"


# ---------------------------------------------------------------- 011 · MySQL 探列分支

def test_011_mysql_probe_and_alter():
    mig = _load_migration_011()
    cursor = _FakeMyCursor(columns=["installation_id", "channel_type"])
    conn = _FakeMyConn(cursor)

    added = mig.ensure_owner_last_ok_columns(conn)

    assert added == ["owner_id", "last_ok_at"]
    alters = [s for s, _ in cursor.statements
              if s.strip().upper().startswith("ALTER TABLE")]
    assert any("owner_id" in s and "VARCHAR(36) NOT NULL DEFAULT ''" in s for s in alters)
    assert any("last_ok_at" in s and "DOUBLE NOT NULL DEFAULT 0" in s for s in alters)
    assert conn.committed >= 1


def test_011_mysql_idempotent_when_columns_present():
    mig = _load_migration_011()
    cursor = _FakeMyCursor(columns=["installation_id", "owner_id", "last_ok_at"])
    conn = _FakeMyConn(cursor)

    assert mig.ensure_owner_last_ok_columns(conn) == []
    assert not [s for s, _ in cursor.statements
                if s.strip().upper().startswith("ALTER TABLE")]


# ---------------------------------------------------------------- 平台迁移 202612110002 盖章收口

def _sqlite_conn(tmp_path, ddl=None):
    conn = sqlite3.connect(str(tmp_path / "plat.db"))
    if ddl:
        conn.execute(ddl)
        conn.commit()
    return conn


def test_platform_migration_table_missing_raises_non_owner(tmp_path):
    from src.kernel.ddl_safety import NonOwnerObject

    conn = _sqlite_conn(tmp_path)             # 无表：非 owner 库
    try:
        with pytest.raises(NonOwnerObject):
            plat.add_owner_last_ok_columns(conn)
        with pytest.raises(NonOwnerObject):
            plat.verify_owner_last_ok_columns(conn)
    finally:
        conn.close()


def test_platform_migration_guard_skip_refuses_silent_stamp(tmp_path, monkeypatch):
    from src.api import db_setup

    conn = _sqlite_conn(tmp_path, _legacy_health_ddl())
    try:
        monkeypatch.setattr(db_setup, "_owned_skip", lambda tbl, what="": True)
        with pytest.raises(RuntimeError):
            plat.add_owner_last_ok_columns(conn)
    finally:
        conn.close()


def test_platform_migration_backfills_and_verifies(tmp_path):
    conn = _sqlite_conn(tmp_path, _legacy_health_ddl())
    try:
        plat.add_owner_last_ok_columns(conn)
        cols = {r[1] for r in conn.execute(
            "PRAGMA table_info(grape_t_channel_health)").fetchall()}
        assert {"owner_id", "last_ok_at"} <= cols
        plat.verify_owner_last_ok_columns(conn)      # 齐全 → 盖章
    finally:
        conn.close()


def test_platform_migration_mysql_view_raises_non_owner(monkeypatch):
    from src.api import db_setup
    from src.kernel.ddl_safety import NonOwnerObject

    cursor = _FakeMyCursor(columns=["installation_id"], table_type="VIEW")
    conn = _FakeMyConn(cursor)
    monkeypatch.setattr(db_setup, "_mysql_backend", lambda: True)
    with pytest.raises(NonOwnerObject):
        plat.add_owner_last_ok_columns(conn)
    with pytest.raises(NonOwnerObject):
        plat.verify_owner_last_ok_columns(conn)


def test_platform_post_check_missing_column_no_stamp(tmp_path):
    conn = _sqlite_conn(tmp_path, _legacy_health_ddl())
    try:
        with pytest.raises(RuntimeError):
            plat.verify_owner_last_ok_columns(conn)
    finally:
        conn.close()
