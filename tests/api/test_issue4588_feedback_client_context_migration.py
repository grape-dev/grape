"""Issue #4588：user_feedback 三列（client_channel/plugin_version/client_os）走注册式迁移。

背景（同 #3731 / #3773 的部署缺口）
----------------------------------
`user_feedback` 的增量列此前统一登记在 `src/domains/mgmt/migrations_ddl.py`
::ALTERS_USER_FEEDBACK_COLUMNS，而该常量只被**冻结老轨** `db_setup._migrate_tables()`
消费：存量库的版本表早已被 legacy-stamp（202610300001）盖帽 → 老轨整段不执行 → 新列
永远不建；而读写侧已经把新列写进 INSERT/SELECT → 线上 1054 Unknown column。

本单三列必须只登记注册式迁移 202611270005（kind=safe + post_check），本文件把
「已盖章存量库也能补列」「二次启动幂等」「补列失败不盖章」三件事钉住。

覆盖（全部走生产同款执行器 `_run_migrations_with_conn`，sqlite 内存库即可）：
1. 已注册、kind=safe、domains=("mgmt",)、带 post_check、且不在冻结老轨常量里；
2. 已盖章存量库跑一遍 → 三列建成、盖一行章、存量行为空串；
3. 再跑一遍 → 幂等，不重复盖章；
4. 补列未生效（静默跳过）→ post_check 拦住，不盖章；
5. 表不在本库（非 owner 域）→ 跳过且不盖章。
"""
import sqlite3

import pytest

from src.api import db_setup as ds

MIG_VERSION = "202611270005"
MIG_NAME = "issue4588-user-feedback-client-context-columns"
TABLE = "user_feedback"
COLUMNS = ("client_channel", "plugin_version", "client_os")


@pytest.fixture
def stamped_db(monkeypatch):
    """存量库模拟：版本表只有 legacy 盖帽，user_feedback 缺三列。"""
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE user_feedback ("
        "id INTEGER PRIMARY KEY, repo_key TEXT, title TEXT, issue_url TEXT, "
        "is_deleted INTEGER NOT NULL DEFAULT 0)")
    conn.execute(
        "INSERT INTO user_feedback (repo_key, title, issue_url) "
        "VALUES ('gitcode:grape-dev/grape', 't', '')")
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


def test_registered_safe_and_not_on_frozen_track():
    """① 注册式迁移在位，且不在冻结老轨常量（_migrate_tables 消费点）里。"""
    mig = _mig()
    assert mig.name == MIG_NAME
    assert mig.kind == "safe"
    assert callable(mig.fn)
    assert callable(mig.post_check), "列存在性可判定，必须带 post_check（Issue #3648）"
    assert tuple(mig.domains) == ("mgmt",), "user_feedback 归 mgmt（三库拓扑下由 mgmt 库补列）"

    from src.domains.mgmt import migrations_ddl as mgmt_mig

    frozen = " ".join(mgmt_mig.ALTERS_USER_FEEDBACK_COLUMNS)
    for col in COLUMNS:
        assert col not in frozen, (
            f"{col} 又回到了冻结老轨 ALTERS_USER_FEEDBACK_COLUMNS：该常量只被 "
            "_migrate_tables() 消费，已盖章存量库永远不执行 → 线上 1054 Unknown column。"
            " 新增列请只登记 register_migration()。"
        )


def test_stamped_db_gets_columns_and_is_stamped(stamped_db):
    """② 已盖章存量库：老轨不执行也能补列，并盖一行章。"""
    assert not (set(COLUMNS) & _columns(stamped_db))
    ds._run_migrations_with_conn(stamped_db, registry=[_mig()])
    cols = _columns(stamped_db)
    missing = [c for c in COLUMNS if c not in cols]
    assert not missing, f"已盖章存量库未补列 {missing} → 读写侧 1054"
    assert _stamped(stamped_db) == 1
    row = stamped_db.execute(
        f"SELECT {', '.join(COLUMNS)} FROM {TABLE}").fetchone()
    assert tuple(row) == ("", "", ""), "存量行不应被回溯写入（保持空串=未知桶）"


def test_second_run_is_idempotent(stamped_db):
    """③ 再跑一遍：0 pending，不重复盖章、不报错。"""
    ds._run_migrations_with_conn(stamped_db, registry=[_mig()])
    ds._run_migrations_with_conn(stamped_db, registry=[_mig()])
    assert _stamped(stamped_db) == 1
    assert set(COLUMNS) <= _columns(stamped_db)


def test_no_stamp_when_column_still_missing(stamped_db, monkeypatch):
    """④ 补列没生效（静默跳过）→ post_check 拦住，不盖章（下次启动重试）。"""
    monkeypatch.setattr(ds, "_ensure_column", lambda *a, **kw: None)
    ds._run_migrations_with_conn(stamped_db, registry=[_mig()])
    assert not (set(COLUMNS) & _columns(stamped_db))
    assert _stamped(stamped_db) == 0, "列没建成却盖章 = 版本号盖死、永不重试"


def test_non_owner_skips_without_stamping(monkeypatch):
    """⑤ 表不在本库（非 owner 域）→ 跳过不盖章，由 mgmt 库收敛。"""
    conn = sqlite3.connect(":memory:")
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
    ds._run_migrations_with_conn(conn, registry=[_mig()])
    assert conn.execute(
        "SELECT COUNT(*) FROM grape_t_schema_migrations WHERE version=?",
        (MIG_VERSION,)).fetchone()[0] == 0
    conn.close()


# ===== 复审整改 2/2：三列查询索引（202611270006）=====
MIG2_VERSION = "202611270006"
MIG2_NAME = "issue4588-user-feedback-client-context-indexes"
INDEXES = ("idx_user_feedback_client_channel", "idx_user_feedback_client_os",
           "idx_user_feedback_plugin_version")


def _mig2():
    return {m.version: m for m in ds._MIGRATIONS}[MIG2_VERSION]


def _indexes(conn):
    return {r[1] for r in conn.execute(f"PRAGMA index_list({TABLE})").fetchall()}


def test_indexes_migration_registered():
    mig = _mig2()
    assert mig.name == MIG2_NAME
    assert mig.kind == "safe"
    assert callable(mig.fn) and callable(mig.post_check)
    assert tuple(mig.domains) == ("mgmt",)


def test_indexes_built_idempotent_and_stamped(stamped_db):
    """存量库先补列（005）再建索引（006）：索引在位、只盖一次章、重跑幂等。"""
    ds._run_migrations_with_conn(stamped_db, registry=[_mig()])
    ds._run_migrations_with_conn(stamped_db, registry=[_mig(), _mig2()])
    missing = [i for i in INDEXES if i not in _indexes(stamped_db)]
    assert not missing, f"索引未建成 {missing} → list/stats 仍全表扫描"
    assert stamped_db.execute(
        "SELECT COUNT(*) FROM grape_t_schema_migrations WHERE version=?",
        (MIG2_VERSION,)).fetchone()[0] == 1

    ds._run_migrations_with_conn(stamped_db, registry=[_mig(), _mig2()])
    assert stamped_db.execute(
        "SELECT COUNT(*) FROM grape_t_schema_migrations WHERE version=?",
        (MIG2_VERSION,)).fetchone()[0] == 1
