"""Issue #5370（PR #2879 第 4 轮复审 F1）：codearts 残留指标心跳列必须走注册式迁移。

与 #3773/#4445 同型风险：``runtime_credentials`` 的 2 列写在心跳 UPDATE 的 SET 列表里，
列不存在即 1054 Unknown column，整条心跳 UPDATE 失败被吞 → 心跳与全部指标断掉。
"""
import sqlite3

import pytest

from src.api import db_setup as ds

MIG_VERSION = "202612030001"
MIG_NAME = "issue5370-codearts-tasks-metrics-columns"
TABLE = "runtime_credentials"
COLUMNS = (
    "codearts_tasks_residual_dirs",
    "codearts_tasks_residual_bytes",
)


@pytest.fixture
def stamped_db(monkeypatch):
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE runtime_credentials ("
        "id INTEGER PRIMARY KEY, token_hash TEXT, name TEXT, cpu_percent REAL DEFAULT 0)")
    conn.execute(
        "INSERT INTO runtime_credentials (token_hash, name) VALUES ('h', 'worker-1')")
    conn.execute(
        "CREATE TABLE grape_t_schema_migrations ("
        "version TEXT PRIMARY KEY, name TEXT, kind TEXT, applied_at TEXT, "
        "duration_ms INTEGER DEFAULT 0, checksum TEXT DEFAULT '')")
    conn.execute(
        "INSERT INTO grape_t_schema_migrations (version,name,kind,applied_at) "
        "VALUES ('202610300001','legacy-run-all-migrations','legacy-stamp','2026-10-30 00:00:00')")
    conn.commit()

    import src.kernel.session_manager as sm
    monkeypatch.setattr(sm, "db", conn, raising=False)
    yield conn
    conn.close()


def _mig():
    return {m.version: m for m in ds._MIGRATIONS}[MIG_VERSION]


def _columns(conn):
    return {r[1] for r in conn.execute(f"PRAGMA table_info({TABLE})").fetchall()}


def _stamped(conn):
    return conn.execute(
        "SELECT COUNT(*) FROM grape_t_schema_migrations WHERE version=?",
        (MIG_VERSION,)).fetchone()[0]


def test_registered_safe_with_post_check():
    mig = _mig()
    assert mig.name == MIG_NAME
    assert mig.kind == "safe"
    assert callable(mig.fn)
    assert callable(mig.post_check)
    assert tuple(mig.domains) == ("runtime",)


def test_stamped_db_gets_columns_and_is_stamped(stamped_db):
    assert not (set(COLUMNS) & _columns(stamped_db))
    ds._run_migrations_with_conn(stamped_db, registry=[_mig()])
    assert set(COLUMNS) <= _columns(stamped_db)
    assert _stamped(stamped_db) == 1
    row = stamped_db.execute(
        f"SELECT {', '.join(COLUMNS)} FROM {TABLE}").fetchone()
    assert row[0] in (0, 0.0) and row[1] in (0, 0.0)


def test_second_run_is_idempotent(stamped_db):
    ds._run_migrations_with_conn(stamped_db, registry=[_mig()])
    ds._run_migrations_with_conn(stamped_db, registry=[_mig()])
    assert _stamped(stamped_db) == 1


def test_post_check_fails_when_column_missing(stamped_db):
    """缺任一列 → post_check 抛错，迁移不盖章（下次启动重试）。"""
    mig = _mig()
    # 只补一列再跑 post_check 应抛错（另一列缺失）
    stamped_db.execute(f"ALTER TABLE {TABLE} ADD COLUMN {COLUMNS[0]} INT DEFAULT 0")
    stamped_db.commit()
    with pytest.raises(RuntimeError):
        mig.post_check(stamped_db)
