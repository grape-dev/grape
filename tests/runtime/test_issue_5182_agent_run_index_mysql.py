from __future__ import annotations

import os
import threading
from urllib.parse import unquote, urlparse

import pytest

_DSN = os.environ.get("GRAPE_TEST_MYSQL_DSN", "").strip()

pytestmark = pytest.mark.skipif(
    not _DSN,
    reason="GRAPE_TEST_MYSQL_DSN 未设置：本用例需要隔离的 MySQL 8（CI 用 service 注入）",
)

_TABLES = ("agent_tasks", "takeover_sessions", "grape_t_schema_migrations")
_MIG_VERSION = "202611260012"
_INDEXES = (
    ("idx_agent_tasks_run_id", "agent_tasks"),
    ("idx_takeover_sessions_run_id", "takeover_sessions"),
)


def _dsn_parts(dsn: str) -> dict:
    u = urlparse(dsn)
    if u.scheme != "mysql" or not u.hostname or not u.path.strip("/"):
        raise pytest.skip(f"GRAPE_TEST_MYSQL_DSN 非法: {dsn!r}")
    return {
        "host": u.hostname,
        "port": u.port or 3306,
        "user": unquote(u.username or ""),
        "password": unquote(u.password or ""),
        "database": u.path.strip("/"),
    }


@pytest.fixture()
def mysql_db(monkeypatch):
    from src.kernel.mysql_compat import MySQLCompatDB
    from src.kernel import owner_db
    import src.api.db_setup as ds

    db = MySQLCompatDB(charset="utf8mb4", **_dsn_parts(_DSN))
    lock = threading.RLock()

    monkeypatch.setattr(ds, "_mysql_backend", lambda: True)
    monkeypatch.setattr(owner_db, "db_pair", lambda domain: (db, lock))
    monkeypatch.setattr(ds, "_ensure_migration_session_lock_timeout",
                        lambda *a, **k: None)

    c = db.cursor()
    for t in _TABLES:
        c.execute(f"DROP TABLE IF EXISTS {t}")
    db.commit()

    version = c.execute("SELECT VERSION()").fetchone()[0]
    if not str(version).startswith("8.") or "mariadb" in str(version).lower():
        pytest.skip(f"本用例需要 MySQL 8（MariaDB 支持 IF NOT EXISTS，测不出缺陷）: {version}")

    c.execute(
        "CREATE TABLE agent_tasks ("
        " id VARCHAR(64) PRIMARY KEY,"
        " event_seq BIGINT DEFAULT 0,"
        " status VARCHAR(32) DEFAULT '',"
        " updated_at DATETIME NULL) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"
    )
    c.execute(
        "CREATE TABLE takeover_sessions ("
        " id VARCHAR(64) PRIMARY KEY,"
        " issue_id VARCHAR(64) DEFAULT '',"
        " created_at DATETIME NULL) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"
    )
    c.execute(
        "CREATE TABLE grape_t_schema_migrations ("
        " version VARCHAR(32) NOT NULL,"
        " name VARCHAR(128) NOT NULL,"
        " kind VARCHAR(16) NOT NULL,"
        " applied_at DATETIME NOT NULL,"
        " duration_ms INT DEFAULT 0,"
        " checksum VARCHAR(64) DEFAULT NULL,"
        " PRIMARY KEY (version)) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"
    )
    db.commit()

    yield db

    c = db.cursor()
    for t in _TABLES:
        try:
            c.execute(f"DROP TABLE IF EXISTS {t}")
            db.commit()
        except Exception:
            db.rollback()
    db.close()


def _read(db, sql, params=None):
    c = db.cursor()
    c.execute(sql, params or ())
    rows = c.fetchall()
    db.commit()
    return rows


def _index_columns(db, table: str) -> dict:
    rows = _read(
        db,
        "SELECT INDEX_NAME, COLUMN_NAME FROM information_schema.statistics "
        "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s ORDER BY SEQ_IN_INDEX",
        (table,),
    )
    out: dict = {}
    for name, col in rows:
        out.setdefault(name, []).append(col)
    return out


def _ledger_rows(db) -> list:
    return _read(
        db,
        "SELECT version, name, kind FROM grape_t_schema_migrations WHERE version=%s",
        (_MIG_VERSION,),
    )


def test_fresh_db_creates_indexes_and_post_check_passes(mysql_db):
    from src.domains.runtime.migrations import agent_run_columns as mig

    mig.add_agent_run_columns(conn=mysql_db)
    mig.verify_agent_run_columns(conn=mysql_db)

    for idx, table in _INDEXES:
        cols = _index_columns(mysql_db, table)
        assert idx in cols, cols
        assert cols[idx] == ["run_id"], cols[idx]

    rows = _read(
        mysql_db,
        "SELECT TABLE_NAME, COLUMN_NAME FROM information_schema.columns "
        "WHERE TABLE_SCHEMA=DATABASE() AND (TABLE_NAME, COLUMN_NAME) IN "
        "(('agent_tasks','run_id'),('agent_tasks','generation'),"
        " ('takeover_sessions','run_id'))",
    )
    assert len(rows) == 3, rows


def test_second_startup_is_idempotent(mysql_db):
    from src.domains.runtime.migrations import agent_run_columns as mig

    mig.add_agent_run_columns(conn=mysql_db)
    mig.add_agent_run_columns(conn=mysql_db)

    for idx, table in _INDEXES:
        cols = _index_columns(mysql_db, table)
        assert cols[idx] == ["run_id"], cols[idx]
    mig.verify_agent_run_columns(conn=mysql_db)


def test_upgrade_db_columns_landed_indexes_missing_converges(mysql_db):
    from src.domains.runtime.migrations import agent_run_columns as mig

    mig.add_agent_run_columns(conn=mysql_db)
    c = mysql_db.cursor()
    for idx, table in _INDEXES:
        c.execute(f"DROP INDEX {idx} ON {table}")
    mysql_db.commit()

    with pytest.raises(RuntimeError) as exc:
        mig.verify_agent_run_columns(conn=mysql_db)
    assert "缺索引" in str(exc.value)

    mig.add_agent_run_columns(conn=mysql_db)
    mig.verify_agent_run_columns(conn=mysql_db)


def test_version_row_stamped_and_restart_runs_nothing(mysql_db):
    import src.api.db_setup as ds
    from src.domains.runtime.migrations import agent_run_columns as mig

    ds_filter = ds.filter_migration_registry
    ds.filter_migration_registry = lambda reg: list(reg or [])
    try:
        entry = ds.Migration(
            version=_MIG_VERSION,
            name="issue4362-agent-run-columns",
            kind="safe",
            fn=mig.add_agent_run_columns,
            domains=("runtime",),
            post_check=mig.verify_agent_run_columns,
        )
        ds._run_migrations_with_conn(mysql_db, registry=[entry], allow_legacy=False)

        rows = _ledger_rows(mysql_db)
        assert rows and rows[0][0] == _MIG_VERSION, rows
        assert rows[0][2] == "safe", rows
        for idx, table in _INDEXES:
            assert _index_columns(mysql_db, table)[idx] == ["run_id"]

        ds._run_migrations_with_conn(mysql_db, registry=[entry], allow_legacy=False)
        assert len(_ledger_rows(mysql_db)) == 1
        for idx, table in _INDEXES:
            assert _index_columns(mysql_db, table)[idx] == ["run_id"]
    finally:
        ds.filter_migration_registry = ds_filter
