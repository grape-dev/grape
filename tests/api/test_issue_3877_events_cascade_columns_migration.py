import sqlite3

import pytest

from src.api import db_setup as ds

MIG_VERSION = "202611250001"
MIG_NAME = "events-cascade-compensation-columns"
TABLE = "events"
COLUMNS = (
    "cascade_reason",
    "report_missing",
    "triggered_by",
    "cascade_task_status",
    "cascade_prev_event_status",
)


def _events_ddl(with_cascade: bool = False) -> str:
    base = (
        "CREATE TABLE events ("
        "seq INTEGER PRIMARY KEY AUTOINCREMENT, repo_key TEXT NOT NULL, "
        "event_type TEXT NOT NULL, issue_id TEXT DEFAULT '', agent_type TEXT DEFAULT '', "
        "scene_id TEXT DEFAULT '', status TEXT DEFAULT 'pending', "
        "exit_code INTEGER DEFAULT NULL, completed_at TEXT DEFAULT '', "
        "result TEXT DEFAULT '', structured_output TEXT DEFAULT ''")
    if with_cascade:
        base += (
            ", cascade_reason TEXT DEFAULT '', report_missing INTEGER DEFAULT 0, "
            "triggered_by TEXT DEFAULT '', cascade_task_status TEXT DEFAULT '', "
            "cascade_prev_event_status TEXT DEFAULT ''")
    return base + ")"


def _seed_ledger(conn) -> None:
    conn.execute(
        "CREATE TABLE grape_t_schema_migrations ("
        "version TEXT PRIMARY KEY, name TEXT, kind TEXT, applied_at TEXT, "
        "duration_ms INTEGER DEFAULT 0, checksum TEXT DEFAULT '')")
    conn.execute(
        "INSERT INTO grape_t_schema_migrations (version,name,kind,applied_at) "
        "VALUES ('202610300001','legacy-run-all-migrations','legacy-stamp','2026-10-30 00:00:00')")


@pytest.fixture
def stamped_db(monkeypatch):
    conn = sqlite3.connect(":memory:")
    conn.execute(_events_ddl())
    conn.execute("INSERT INTO events (repo_key, event_type) VALUES ('gitcode:o/r', 'a2a_event')")
    _seed_ledger(conn)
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


def test_registered_safe_owner_domain_and_has_post_check():
    mig = _mig()
    assert mig.name == MIG_NAME
    assert mig.kind == "safe"
    assert callable(mig.fn)
    assert callable(mig.post_check), "五列存在性可判定，必须带 post_check（Issue #3648）"
    assert tuple(mig.domains) == ("runtime",), "events 归 runtime（configs/table_ownership.json）"

    from src.domains.runtime import schema_ddl
    from src.domains.runtime.migrations import events_cascade_columns as mig_mod

    ddl_text = schema_ddl._EVENTS_TABLE_DDL
    for col, col_ddl in mig_mod.COLUMNS:
        assert col in COLUMNS
        assert f"{col} {col_ddl}" in ddl_text, (
            f"{col} 的列定义 {col_ddl!r} 与 schema_ddl._EVENTS_TABLE_DDL 不一致")


def test_stamped_db_gets_columns_and_is_stamped(stamped_db, monkeypatch):
    called = {"legacy": 0}

    def _boom():
        called["legacy"] += 1

    monkeypatch.setattr(ds, "_run_all_migrations", _boom)

    assert not (set(COLUMNS) & _columns(stamped_db))
    ds._run_migrations_with_conn(stamped_db, registry=[_mig()])
    assert set(COLUMNS) <= _columns(stamped_db), (
        "已盖章存量库未补列 → cascade 终态 UPDATE 将 1054 Unknown column")
    assert _stamped(stamped_db) == 1
    assert called["legacy"] == 0, "已盖章存量库不得回落到 legacy 全量轨道"
    row = stamped_db.execute(
        f"SELECT {', '.join(COLUMNS)} FROM events WHERE seq=1").fetchone()
    assert row[0] == "" and int(row[1]) == 0 and row[2] == ""


def test_second_run_is_idempotent(stamped_db):
    ds._run_migrations_with_conn(stamped_db, registry=[_mig()])
    ds._run_migrations_with_conn(stamped_db, registry=[_mig()])
    assert _stamped(stamped_db) == 1
    assert set(COLUMNS) <= _columns(stamped_db)


def test_no_stamp_when_columns_partially_missing(stamped_db, monkeypatch):
    real = ds._ensure_column

    def _only_first(c, tbl, col, ddl, **kw):
        if col == COLUMNS[0]:
            return real(c, tbl, col, ddl, **kw)
        return None

    monkeypatch.setattr(ds, "_ensure_column", _only_first)
    ds._run_migrations_with_conn(stamped_db, registry=[_mig()])
    present = _columns(stamped_db)
    assert COLUMNS[0] in present
    assert COLUMNS[2] not in present
    assert _stamped(stamped_db) == 0, "五列没补齐却盖章 = 版本号盖死、永不重试"


def test_non_owner_skips_without_stamping(monkeypatch):
    conn = sqlite3.connect(":memory:")
    _seed_ledger(conn)
    conn.commit()

    import src.kernel.session_manager as sm
    monkeypatch.setattr(sm, "db", conn, raising=False)
    ds._run_migrations_with_conn(conn, registry=[_mig()])
    assert conn.execute(
        "SELECT COUNT(*) FROM grape_t_schema_migrations WHERE version=?",
        (MIG_VERSION,)).fetchone()[0] == 0
    conn.close()


def test_unregistered_migration_does_not_touch_stamped_db(stamped_db):
    ds._run_migrations_with_conn(stamped_db, registry=[])
    assert not (set(COLUMNS) & _columns(stamped_db))
    assert _stamped(stamped_db) == 0
