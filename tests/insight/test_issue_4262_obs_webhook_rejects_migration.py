import sqlite3

import pytest

from src.api import db_setup as D
from src.domains.insight.observability import webhook_rejects as wr

TABLE_MIG = "202611240016"
INDEX_MIG = "202611250006"


def _conn(tmp_path):
    conn = sqlite3.connect(str(tmp_path / "mig.db"))
    conn.execute(D._SCHEMA_MIGRATIONS_DDL)
    return conn


def _stamp(conn, version, name):
    conn.execute(
        "INSERT INTO grape_t_schema_migrations (version, name, kind, applied_at) "
        "VALUES (?, ?, 'safe', '2026-11-25 00:00:00')",
        (version, name))
    conn.commit()


def _table_exists(conn):
    return bool(conn.execute(
        "SELECT 1 FROM sqlite_master WHERE name=? AND type='table'", (wr.TABLE,)).fetchone())


def _index_exists(conn):
    return D._index_present(conn.cursor(), wr.TABLE, wr.TIME_INDEX)



def test_registry_declares_table_migration_before_index_migration():
    reg = {m.version: m for m in D._MIGRATIONS}
    table = reg[TABLE_MIG]
    assert table.name == "create-obs-webhook-rejects-table"
    assert table.domains == ("insight",), "建表 SQL 归 insight 域（跨域守卫 P0-2）"
    assert callable(table.post_check), "建表迁移必须带后置校验（fn 返回≠目标到位）"

    index = reg[INDEX_MIG]
    assert index.name == "obs-webhook-rejects-time-repo-index"
    assert index.domains == ("insight",)
    assert callable(index.post_check)

    assert TABLE_MIG < INDEX_MIG, "建表迁移必须先于索引迁移执行（同批首次启动）"


def test_table_still_registered_in_new_tables_for_fresh_install():
    from src.api import db_setup as _D
    assert wr.TABLE in {name for name, _ddl in _D._NEW_TABLES}



def test_index_migration_creates_missing_table_then_index(tmp_path):
    conn = _conn(tmp_path)
    assert not _table_exists(conn) and not _index_exists(conn)

    wr.ensure_time_index(conn)

    assert _table_exists(conn), "表缺失时索引迁移须先建表（否则 1146 永不盖章）"
    assert _index_exists(conn)
    wr.verify_time_index(conn)


def test_index_migration_is_idempotent(tmp_path):
    conn = _conn(tmp_path)
    assert wr.ensure_time_index(conn) is True
    assert wr.ensure_time_index(conn) is False
    assert wr.ensure_table(conn) is False



def test_stamped_ledger_with_missing_targets_is_red_then_recovers(tmp_path):
    conn = _conn(tmp_path)
    _stamp(conn, TABLE_MIG, "create-obs-webhook-rejects-table")
    _stamp(conn, INDEX_MIG, "obs-webhook-rejects-time-repo-index")
    assert not _table_exists(conn)

    with pytest.raises(RuntimeError, match="缺失"):
        wr.verify_time_index(conn)

    wr.ensure_table(conn)
    wr.verify_table(conn)
    with pytest.raises(RuntimeError, match=wr.TIME_INDEX):
        wr.verify_time_index(conn)

    wr.ensure_time_index(conn)
    wr.verify_time_index(conn)


def test_verify_table_rejects_absent_table(tmp_path):
    conn = _conn(tmp_path)
    with pytest.raises(RuntimeError, match=TABLE_MIG):
        wr.verify_table(conn)



def test_verify_migration_targets_reports_insight_drift(monkeypatch):
    def _boom(conn=None):
        raise RuntimeError("grape_t_obs_webhook_rejects 缺失")

    monkeypatch.setattr(wr, "verify_time_index", _boom)
    failures = D.verify_migration_targets(domain="insight")
    assert any("insight grape_t_obs_webhook_rejects" in f for f in failures), failures
