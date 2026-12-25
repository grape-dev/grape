import sqlite3
from collections import Counter
from pathlib import Path

import pytest

from src.api import db_setup as D
from src.domains.runtime.migrations import ensure_cloud_sandboxes_table as mig

OLD_VERSION = "202611180001"
NEW_VERSION = "202611240004"
MIG_NAME = "ensure-cloud-sandboxes-in-runtime"
STAMPED_OTHER_NAME = "issue2761-skill-classification-columns"


def _fresh_sqlite():
    conn = sqlite3.connect(":memory:")
    conn.execute(D._SCHEMA_MIGRATIONS_DDL)
    conn.execute(
        "INSERT INTO grape_t_schema_migrations (version, name, kind, applied_at) "
        "VALUES (?, ?, 'legacy-stamp', '2026-10-30 00:00:00')",
        (D._LEGACY_STAMP_VERSION, D._LEGACY_STAMP_NAME))
    return conn


def _stale_stamp(conn, version, name):
    conn.execute(
        "INSERT INTO grape_t_schema_migrations (version, name, kind, applied_at) "
        "VALUES (?, ?, 'safe', '2026-11-18 00:00:00')",
        (version, name))
    conn.commit()


def _ledger_name(conn, version):
    row = conn.execute(
        "SELECT name FROM grape_t_schema_migrations WHERE version=?", (version,)
    ).fetchone()
    return row[0] if row else ""


def _apply_real_ddl(conn):
    c = conn.cursor()
    c.execute(mig._DDL)
    for idx in mig._INDEXES:
        c.execute(idx)
    conn.commit()



def test_old_version_not_registered():
    reg = {m.version for m in D._MIGRATIONS}
    assert OLD_VERSION not in reg, f"撞号旧版本仍被注册: {OLD_VERSION}"


def test_new_version_registered_with_postcheck():
    reg = {m.version: m for m in D._MIGRATIONS}
    m = reg.get(NEW_VERSION)
    assert m is not None, f"renumber 后的新号未注册: {NEW_VERSION}"
    assert m.name == MIG_NAME
    assert m.domains == ("runtime",)
    assert callable(m.post_check), "ensure-cloud-sandboxes 必须带后置校验（#3846 兜底）"


def test_migration_module_docstring_and_logs_use_new_version():
    src = Path(mig.__file__).read_text(encoding="utf-8")
    assert OLD_VERSION not in src, "迁移文件内仍残留旧版本号 202611180001"



def test_postcheck_flags_missing_table():
    conn = sqlite3.connect(":memory:")
    try:
        with pytest.raises(RuntimeError, match="grape_t_cloud_sandboxes"):
            mig._postcheck_cloud_sandboxes(conn=conn)
    finally:
        conn.close()


def test_postcheck_flags_missing_indexes():
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute(mig._DDL)
        conn.commit()
        with pytest.raises(RuntimeError, match="索引"):
            mig._postcheck_cloud_sandboxes(conn=conn)
    finally:
        conn.close()


def test_postcheck_passes_when_table_and_indexes_present():
    conn = sqlite3.connect(":memory:")
    try:
        _apply_real_ddl(conn)
        assert sorted(mig._postcheck_cloud_sandboxes(conn=conn)) == sorted(
            ("idx_cloud_sandboxes_repo", "idx_cloud_sandboxes_state",
             "idx_cloud_sandboxes_task"))
    finally:
        conn.close()



def test_collision_with_postcheck_reconciles(tmp_path):
    conn = sqlite3.connect(str(tmp_path / "mig.db"))
    try:
        conn.execute(D._SCHEMA_MIGRATIONS_DDL)
        _stale_stamp(conn, NEW_VERSION, STAMPED_OTHER_NAME)
        calls = []

        def _fn():
            calls.append("fn")
            _apply_real_ddl(conn)

        D._run_migrations_with_conn(conn, registry=[
            D.Migration(NEW_VERSION, MIG_NAME, "safe", _fn,
                        post_check=lambda: mig._postcheck_cloud_sandboxes(conn=conn)),
        ])
        assert calls == ["fn"], "撞号且目标缺失时未重跑幂等迁移（未进 reconcile）"
        assert _ledger_name(conn, NEW_VERSION) == MIG_NAME, "收敛后未改盖新名"
    finally:
        conn.close()


def test_collision_without_postcheck_errors_and_skips(tmp_path, caplog):
    conn = sqlite3.connect(str(tmp_path / "mig.db"))
    try:
        conn.execute(D._SCHEMA_MIGRATIONS_DDL)
        _stale_stamp(conn, NEW_VERSION, STAMPED_OTHER_NAME)
        calls = []
        with caplog.at_level("ERROR"):
            D._run_migrations_with_conn(conn, registry=[
                D.Migration(NEW_VERSION, MIG_NAME, "safe", lambda: calls.append(1)),
            ])
        assert calls == [], "无后置校验的撞号项不应执行迁移 fn"
        assert _ledger_name(conn, NEW_VERSION) == STAMPED_OTHER_NAME, "台账被误改"
        errors = [r for r in caplog.records if r.levelname == "ERROR"]
        assert any("撞号" in r.getMessage() for r in errors), "撞号未报 ERROR"
    finally:
        conn.close()



def test_registry_versions_unique():
    dups = {v: c for v, c in Counter(m.version for m in D._MIGRATIONS).items() if c > 1}
    assert not dups, f"register_migration 注册表版本号重复: {dups}"



def test_existing_ledger_old_row_preserved_new_row_stamped(tmp_path, monkeypatch):
    conn = sqlite3.connect(str(tmp_path / "mig.db"))
    try:
        conn.execute(D._SCHEMA_MIGRATIONS_DDL)
        _stale_stamp(conn, OLD_VERSION, STAMPED_OTHER_NAME)
        from src.kernel import session_manager as sm
        monkeypatch.setattr(sm, "db", conn)
        D._run_migrations_with_conn(conn, registry=[D.Migration(**mig.MIGRATION)])
        assert _ledger_name(conn, OLD_VERSION) == STAMPED_OTHER_NAME, "存量旧行被误改/误删"
        assert _ledger_name(conn, NEW_VERSION) == MIG_NAME, "新号未盖章"
        assert mig._postcheck_cloud_sandboxes(conn=conn) == list(mig.INDEX_NAMES), \
            "迁移执行后表与三索引未在位"
    finally:
        conn.close()


def test_duplicate_registration_reports_error_and_is_detectable(caplog):
    snapshot = list(D._MIGRATIONS)
    dup_version = snapshot[0].version
    prev_name = snapshot[0].name
    probe_name = "issue3846-probe-duplicate-registration"
    try:
        with caplog.at_level("ERROR"):
            D.register_migration(dup_version, probe_name, "safe", fn=lambda: None)
        assert any("撞号" in r.getMessage() and dup_version in r.getMessage()
                   and prev_name in r.getMessage()
                   for r in caplog.records), "重复登记未报 ERROR（含 version 与占用名）"
        dups = {v: c for v, c in Counter(m.version for m in D._MIGRATIONS).items()
                if c > 1}
        assert dups == {dup_version: 2}, f"唯一性门禁未检出重复登记: {dups}"
    finally:
        D._MIGRATIONS[:] = snapshot
    assert len(D._MIGRATIONS) == len(snapshot)
