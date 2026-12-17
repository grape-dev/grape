"""Issue #6864 热修迁移回归：零交付列 + agent_tasks(repo_key, issue_id) 组合索引。

覆盖（生产同款执行器 `_run_migrations_with_conn`，sqlite 内存库即可）：
1. 两条迁移已注册（kind=safe + post_check），zero_delivery_tasks 已从冻结老轨
   常量撤出；
2. 已盖章存量库补列/建索引并盖章，重跑幂等；
3. 列没补齐 → post_check 拦住不盖章（禁止「版本号盖死、列缺着」）；
4. 索引 fn 幂等（已在位跳过 / 1061 视为建成）。
"""
import sqlite3

import pytest

from src.api import db_setup as ds

ZERO_MIG_VERSION = "202612150001"
ZERO_MIG_NAME = "issue6864-zero-delivery-column"
IDX_MIG_VERSION = "202612150002"
IDX_MIG_NAME = "issue6864-agent-tasks-repo-issue-index"
SCORES_TABLE = "runtime_health_scores"
TASKS_TABLE = "agent_tasks"
COLUMN = "zero_delivery_tasks"
INDEX_NAME = "idx_agent_tasks_repo_issue"

_OLD_SCORES_DDL = """
CREATE TABLE runtime_health_scores (
    runtime_id          INTEGER PRIMARY KEY,
    health_score        INTEGER NOT NULL DEFAULT 100,
    total_tasks         INTEGER NOT NULL DEFAULT 0,
    failed_tasks        INTEGER NOT NULL DEFAULT 0,
    completed_tasks     INTEGER NOT NULL DEFAULT 0,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    failure_rate        REAL NOT NULL DEFAULT 0.0,
    last_status         TEXT DEFAULT '',
    window_days         INTEGER NOT NULL DEFAULT 7,
    updated_at          TEXT DEFAULT (datetime('now'))
)"""

_MIN_TASKS_DDL = """
CREATE TABLE agent_tasks (
    id TEXT PRIMARY KEY,
    repo_key TEXT DEFAULT '',
    issue_id TEXT DEFAULT '',
    status TEXT DEFAULT ''
)"""


@pytest.fixture
def stamped_db(monkeypatch):
    """存量库模拟：legacy 盖帽，runtime_health_scores 旧 schema、agent_tasks 无索引。"""
    conn = sqlite3.connect(":memory:")
    conn.execute(_OLD_SCORES_DDL)
    conn.execute(
        "INSERT INTO runtime_health_scores (runtime_id, health_score) VALUES (7, 88)")
    conn.execute(_MIN_TASKS_DDL)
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


def _mig(version):
    return {m.version: m for m in ds._MIGRATIONS}[version]


def _columns(conn):
    return {r[1] for r in conn.execute(f"PRAGMA table_info({SCORES_TABLE})").fetchall()}


def _indexes(conn):
    return {r[1] for r in conn.execute(f"PRAGMA index_list({TASKS_TABLE})").fetchall()}


def _stamped(conn, version):
    return conn.execute(
        "SELECT COUNT(*) FROM grape_t_schema_migrations WHERE version=?",
        (version,)).fetchone()[0]


def test_zero_delivery_registered_and_off_frozen_track():
    mig = _mig(ZERO_MIG_VERSION)
    assert mig.name == ZERO_MIG_NAME
    assert mig.kind == "safe"
    assert callable(mig.post_check), "列存在性可判定，必须带 post_check（Issue #3648）"
    assert tuple(mig.domains) == ("runtime",)

    from src.domains.runtime import migrations_ddl as runtime_mig

    frozen = " ".join(runtime_mig.ALTERS_SKILL_ENGINE_COLUMNS)
    assert COLUMN not in frozen, (
        f"{COLUMN} 又回到了冻结老轨 ALTERS_SKILL_ENGINE_COLUMNS：该常量只被 "
        "_migrate_tables() 消费，已盖章存量库永不执行 → 读侧 1054 Unknown column +"
        " 现算风暴（Issue #6864）。新增列请只登记 register_migration()。"
    )


def test_repo_issue_index_registered():
    mig = _mig(IDX_MIG_VERSION)
    assert mig.name == IDX_MIG_NAME
    assert mig.kind == "safe"
    assert callable(mig.post_check)
    assert tuple(mig.domains) == ("runtime",)


def test_stamped_db_gets_column_and_index(stamped_db):
    """已盖章存量库：老轨不执行也能补列 + 建索引，各盖一行章。"""
    assert COLUMN not in _columns(stamped_db)
    assert INDEX_NAME not in _indexes(stamped_db)
    ds._run_migrations_with_conn(
        stamped_db, registry=[_mig(ZERO_MIG_VERSION), _mig(IDX_MIG_VERSION)])
    assert COLUMN in _columns(stamped_db), "存量库未补列 → 读健康分 1054"
    assert INDEX_NAME in _indexes(stamped_db), "存量库未建索引 → 取消 UPDATE 逐行扫 + 行锁 69-81s"
    assert _stamped(stamped_db, ZERO_MIG_VERSION) == 1
    assert _stamped(stamped_db, IDX_MIG_VERSION) == 1


def test_second_run_is_idempotent(stamped_db):
    ds._run_migrations_with_conn(
        stamped_db, registry=[_mig(ZERO_MIG_VERSION), _mig(IDX_MIG_VERSION)])
    ds._run_migrations_with_conn(
        stamped_db, registry=[_mig(ZERO_MIG_VERSION), _mig(IDX_MIG_VERSION)])
    assert _stamped(stamped_db, ZERO_MIG_VERSION) == 1
    assert _stamped(stamped_db, IDX_MIG_VERSION) == 1
    assert COLUMN in _columns(stamped_db)
    assert INDEX_NAME in _indexes(stamped_db)


def test_no_stamp_when_column_missing(stamped_db, monkeypatch):
    """列没补上 → post_check 拦住，不盖章（下次启动重试）。"""
    real = ds._ensure_column

    def _never(c, tbl, col, ddl, **kw):
        return None

    monkeypatch.setattr(ds, "_ensure_column", _never)
    ds._run_migrations_with_conn(stamped_db, registry=[_mig(ZERO_MIG_VERSION)])
    assert COLUMN not in _columns(stamped_db)
    assert _stamped(stamped_db, ZERO_MIG_VERSION) == 0, "列没补上却盖章 = 版本号盖死、永不重试"


def test_index_fn_idempotent_when_present(stamped_db):
    """索引已在位 → fn 跳过不报错（幂等路径）。"""
    from src.domains.runtime.migrations.agent_tasks_repo_issue_index import (
        ensure_agent_tasks_repo_issue_index, verify_agent_tasks_repo_issue_index)
    ensure_agent_tasks_repo_issue_index()
    first = _indexes(stamped_db)
    ensure_agent_tasks_repo_issue_index()
    assert first == _indexes(stamped_db)
    verify_agent_tasks_repo_issue_index()  # 在位即通过
