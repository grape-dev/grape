"""兼容修复：存量 Provider 的 provider_workers 绑定回填回归。"""
from __future__ import annotations

import sqlite3

import pytest


CONFIG_DDL = """
CREATE TABLE grape_t_sandbox_provider_config (
    id VARCHAR(191) PRIMARY KEY,
    platform VARCHAR(32) DEFAULT '',
    endpoint VARCHAR(255) DEFAULT '',
    runtime_credential_id INTEGER DEFAULT 0,
    created_at DATETIME
)
"""


def _make_db(rows):
    conn = sqlite3.connect(":memory:")
    conn.execute(CONFIG_DDL)
    conn.executemany(
        "INSERT INTO grape_t_sandbox_provider_config "
        "(id, platform, endpoint, runtime_credential_id, created_at) VALUES (?,?,?,?,?)",
        rows,
    )
    conn.commit()
    return conn


def test_backfill_adds_primary_for_legacy_provider_and_is_idempotent():
    from src.domains.mgmt.migrations.worker_core import ensure_worker_core_schema

    conn = _make_db([
        ("p-legacy", "cube", "https://cube.example", 101, "2026-12-01 10:00:00"),
        ("p-zero", "cube", "https://cube.example", 0, "2026-12-01 10:00:00"),
    ])
    try:
        ensure_worker_core_schema(conn)
        rows = conn.execute(
            "SELECT provider_id, credential_id, role, created_by, created_at "
            "FROM grape_t_sandbox_provider_workers ORDER BY provider_id"
        ).fetchall()
        assert len(rows) == 1
        pid, cid, role, created_by, created_at = rows[0]
        assert (pid, cid, role, created_by) == ("p-legacy", 101, "primary", "legacy-backfill")
        assert created_at
        # 旧语义字段保留：runtime_credential_id 不被改写，回填只新增绑定行。
        legacy = conn.execute(
            "SELECT runtime_credential_id FROM grape_t_sandbox_provider_config "
            "WHERE id='p-legacy'"
        ).fetchone()
        assert legacy == (101,)
        # runtime_credential_id=0 的 Provider 不生成伪绑定。
        assert conn.execute(
            "SELECT COUNT(*) FROM grape_t_sandbox_provider_workers "
            "WHERE provider_id='p-zero'"
        ).fetchone()[0] == 0

        # 重复迁移：不重复、不覆盖既有绑定。
        ensure_worker_core_schema(conn)
        ensure_worker_core_schema(conn)
        assert conn.execute(
            "SELECT COUNT(*) FROM grape_t_sandbox_provider_workers"
        ).fetchone()[0] == 1
    finally:
        conn.close()


def test_promote_chunk_is_env_configurable(monkeypatch):
    from src.domains.mgmt.migrations import worker_core as wc

    monkeypatch.delenv("PROVIDER_BINDING_PROMOTE_CHUNK", raising=False)
    assert wc.provider_binding_promote_chunk() == 200
    monkeypatch.setenv("PROVIDER_BINDING_PROMOTE_CHUNK", "7")
    assert wc.provider_binding_promote_chunk() == 7
    monkeypatch.setenv("PROVIDER_BINDING_PROMOTE_CHUNK", "0")
    assert wc.provider_binding_promote_chunk() == 1


def test_backfill_promotes_existing_member_for_primary_credential():
    from src.domains.mgmt.migrations.worker_core import ensure_worker_core_schema

    conn = _make_db([
        ("p-existing", "cube", "https://cube.example", 202, "2026-12-01 10:00:00"),
    ])
    try:
        ensure_worker_core_schema(conn)
        conn.execute(
            "UPDATE grape_t_sandbox_provider_workers SET role='member', created_by='ops' "
            "WHERE provider_id='p-existing'"
        )
        conn.commit()
        ensure_worker_core_schema(conn)
        row = conn.execute(
            "SELECT role, created_by FROM grape_t_sandbox_provider_workers "
            "WHERE provider_id='p-existing'"
        ).fetchone()
        assert row == ("primary", "ops")
    finally:
        conn.close()


def test_backfill_keeps_existing_primary_and_unrelated_member_binding():
    from src.domains.mgmt.migrations.worker_core import (
        _PROVIDER_WORKERS_DDL, ensure_worker_core_schema,
    )

    conn = _make_db([
        ("p-existing", "cube", "https://cube.example", 202, "2026-12-01 10:00:00"),
    ])
    try:
        conn.execute(_PROVIDER_WORKERS_DDL)
        conn.execute(
            "INSERT INTO grape_t_sandbox_provider_workers "
            "(provider_id, credential_id, role, created_by, created_at) "
            "VALUES (?,?,?,?,?)",
            ("p-existing", 999, "primary", "ops", "2026-12-01 10:00:00"),
        )
        conn.execute(
            "INSERT INTO grape_t_sandbox_provider_workers "
            "(provider_id, credential_id, role, created_by, created_at) "
            "VALUES (?,?,?,?,?)",
            ("p-existing", 202, "member", "ops", "2026-12-01 10:00:00"),
        )
        conn.commit()
        ensure_worker_core_schema(conn)
        rows = dict(conn.execute(
            "SELECT credential_id, role FROM grape_t_sandbox_provider_workers "
            "WHERE provider_id='p-existing'"
        ).fetchall())
        assert rows == {999: "primary", 202: "member"}
    finally:
        conn.close()


def test_backfill_skips_shared_credential_conflict_without_blocking_startup(caplog):
    from src.domains.mgmt.migrations.worker_core import ensure_worker_core_schema

    conn = _make_db([
        ("p-first", "cube", "https://cube.example", 404, "2026-12-01 10:00:00"),
        ("p-second", "cube", "https://cube.example", 404, "2026-12-01 10:00:00"),
    ])
    try:
        with caplog.at_level("ERROR"):
            ensure_worker_core_schema(conn)
        assert conn.execute(
            "SELECT COUNT(*) FROM grape_t_sandbox_provider_workers"
        ).fetchone()[0] == 1
        assert any("404" in r.getMessage() for r in caplog.records)
    finally:
        conn.close()


def test_insert_ignore_dialect_selection(monkeypatch):
    from src.domains.mgmt.migrations import worker_core
    from src.kernel import mysql_compat

    conn = _make_db([])
    try:
        assert worker_core._insert_ignore_prefix(conn) == "INSERT OR IGNORE"
    finally:
        conn.close()

    monkeypatch.setattr(mysql_compat, "get_db_backend", lambda: "mysql")
    assert worker_core._insert_ignore_prefix(object()) == "INSERT IGNORE"
    sql = worker_core.provider_workers_backfill_sql("INSERT IGNORE")
    assert sql.startswith("INSERT IGNORE INTO grape_t_sandbox_provider_workers")
    # 回填不得碰 provider_config.created_at（生产 MySQL DATETIME 与 '' 比较会报 1525）。
    assert "NULLIF" not in sql
    assert "provider_config.created_at" not in sql
    assert "runtime_credential_id" in sql


def test_backfill_migration_failure_is_not_swallowed(monkeypatch):
    from src.domains.mgmt.migrations import worker_core

    conn = _make_db([("p-fail", "cube", "https://cube.example", 303, "2026-12-01 10:00:00")])
    try:
        def _boom(_prefix):
            raise RuntimeError("backfill failed")

        monkeypatch.setattr(worker_core, "provider_workers_backfill_sql", _boom)
        with pytest.raises(RuntimeError, match="backfill failed"):
            worker_core.ensure_worker_core_schema(conn)
    finally:
        conn.close()


def test_new_migration_202612250001_backfills_after_004_already_stamped():
    """202612230004 已盖章的库：只跑 pending 新迁移即可完成回填并过后置校验。"""
    from src.api import db_setup
    from src.domains.mgmt.migrations.worker_core import _PROVIDER_WORKERS_DDL

    applied = {
        "202612230004", "202612230005", "202612230006",
        "202612230007", "202612230008",
    }
    pending = [m for m in db_setup._MIGRATIONS if m.version not in applied]
    target = [m for m in pending if m.version == "202612250001"]
    assert len(target) == 1, [m.version for m in pending]
    mig = target[0]
    assert mig.name == "provider-worker-bindings-backfill"
    assert mig.kind == "backfill"

    conn = _make_db([
        ("p-legacy", "cube", "https://cube.example", 404, "2026-12-01 10:00:00"),
        ("p-zero", "cube", "https://cube.example", 0, "2026-12-01 10:00:00"),
    ])
    try:
        conn.execute(_PROVIDER_WORKERS_DDL)
        conn.commit()

        # 回填前 post_check 必须拦截（不允许空跑盖章）。
        with pytest.raises(RuntimeError, match="202612250001 post_check"):
            mig.post_check(conn)

        mig.fn(conn)
        mig.post_check(conn)
        rows = conn.execute(
            "SELECT provider_id, credential_id, role, created_by "
            "FROM grape_t_sandbox_provider_workers ORDER BY provider_id"
        ).fetchall()
        assert rows == [("p-legacy", 404, "primary", "legacy-backfill")]
        assert conn.execute(
            "SELECT COUNT(*) FROM grape_t_sandbox_provider_workers "
            "WHERE provider_id='p-zero'"
        ).fetchone()[0] == 0

        # 幂等：重跑不产生重复绑定。
        mig.fn(conn)
        mig.post_check(conn)
        assert conn.execute(
            "SELECT COUNT(*) FROM grape_t_sandbox_provider_workers"
        ).fetchone()[0] == 1
    finally:
        conn.close()


def test_migration_promotes_existing_member_binding_for_primary_credential():
    from src.api import db_setup
    from src.domains.mgmt.migrations.worker_core import _PROVIDER_WORKERS_DDL

    mig = [m for m in db_setup._MIGRATIONS if m.version == "202612250001"][0]
    conn = _make_db([("p-member", "cube", "https://cube.example", 505,
                      "2026-12-01 10:00:00")])
    try:
        conn.execute(_PROVIDER_WORKERS_DDL)
        conn.execute(
            "INSERT INTO grape_t_sandbox_provider_workers "
            "(provider_id, credential_id, role, created_by, created_at) "
            "VALUES (?,?,?,?,?)",
            ("p-member", 505, "member", "ops", "2026-12-01 10:00:00"),
        )
        conn.commit()
        mig.fn(conn)
        mig.post_check(conn)
        row = conn.execute(
            "SELECT role, created_by FROM grape_t_sandbox_provider_workers "
            "WHERE provider_id='p-member'"
        ).fetchone()
        assert row == ("primary", "ops")
    finally:
        conn.close()


def test_migration_skips_shared_credential_conflict_with_error_log(caplog):
    from src.api import db_setup
    from src.domains.mgmt.migrations.worker_core import _PROVIDER_WORKERS_DDL

    mig = [m for m in db_setup._MIGRATIONS if m.version == "202612250001"][0]
    conn = _make_db([
        ("p-a", "cube", "https://cube.example", 606, "2026-12-01 10:00:00"),
        ("p-b", "cube", "https://cube.example", 606, "2026-12-01 10:00:00"),
    ])
    try:
        conn.execute(_PROVIDER_WORKERS_DDL)
        conn.commit()
        with caplog.at_level("ERROR"):
            mig.fn(conn)
            mig.post_check(conn)
        assert conn.execute(
            "SELECT COUNT(*) FROM grape_t_sandbox_provider_workers"
        ).fetchone()[0] == 1
        assert any("606" in r.getMessage() for r in caplog.records)
    finally:
        conn.close()


def test_migration_fails_shared_credential_group_with_no_owned_binding():
    from src.api import db_setup
    from src.domains.mgmt.migrations.worker_core import _PROVIDER_WORKERS_DDL

    mig = [m for m in db_setup._MIGRATIONS if m.version == "202612250001"][0]
    conn = _make_db([
        ("p-a", "cube", "https://cube.example", 707, "2026-12-01 10:00:00"),
        ("p-b", "cube", "https://cube.example", 707, "2026-12-01 10:00:00"),
    ])
    try:
        conn.execute(_PROVIDER_WORKERS_DDL)
        # 唯一绑定位被组外 Provider 占用：共享组内两个 Provider 都无归属绑定。
        conn.execute(
            "INSERT INTO grape_t_sandbox_provider_workers "
            "(provider_id, credential_id, role, created_by, created_at) "
            "VALUES (?,?,?,?,?)",
            ("p-other", 707, "primary", "ops", "2026-12-01 10:00:00"),
        )
        conn.commit()
        with pytest.raises(RuntimeError, match="共享凭据组内无任何归属绑定"):
            mig.fn(conn)
        with pytest.raises(RuntimeError, match="202612250001 post_check 未收敛：共享凭据组内无任何归属绑定"):
            mig.post_check(conn)
    finally:
        conn.close()
