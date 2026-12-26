from __future__ import annotations

import sqlite3

import pytest

from src.domains.runtime.migrations import event_skipped_lookup_indexes as mig

VERSION = "202612260002"
NAME = "event-skipped-lookup-indexes"

_EVENT_SKIPPED_DDL = """
CREATE TABLE event_skipped (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    repo_key TEXT NOT NULL,
    issue_id TEXT DEFAULT '',
    event_type TEXT DEFAULT '',
    reason TEXT DEFAULT '',
    detail TEXT DEFAULT '',
    created_at TEXT DEFAULT ''
)
"""


class _Lock:
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


@pytest.fixture()
def conn(monkeypatch):
    c = sqlite3.connect(":memory:")
    c.execute(_EVENT_SKIPPED_DDL)
    c.commit()

    import src.kernel.session_manager as sm
    monkeypatch.setattr(sm, "db", c, raising=False)
    monkeypatch.setattr(sm, "db_lock", _Lock(), raising=False)
    monkeypatch.setenv("DEVOPS_DB_BACKEND", "sqlite")
    yield c
    c.close()


def _index_shape(c, name: str):
    rows = c.execute(f"PRAGMA index_info('{name}')").fetchall() or []
    return tuple(r[2] for r in rows)


def test_ensure_creates_indexes_with_expected_columns(conn):
    mig.ensure_event_skipped_lookup_indexes()
    assert _index_shape(conn, "idx_event_skipped_repo_issue_reason") == (
        "repo_key", "issue_id", "reason", "id")
    assert _index_shape(conn, "idx_event_skipped_repo_issue_event_type") == (
        "repo_key", "issue_id", "event_type", "id")
    mig.verify_event_skipped_lookup_indexes()


def test_ensure_is_idempotent(conn):
    mig.ensure_event_skipped_lookup_indexes()
    mig.ensure_event_skipped_lookup_indexes()
    assert _index_shape(conn, "idx_event_skipped_repo_issue_reason") == (
        "repo_key", "issue_id", "reason", "id")


def test_ensure_rejects_existing_index_with_different_shape(conn):
    conn.execute(
        "CREATE INDEX idx_event_skipped_repo_issue_reason "
        "ON event_skipped(repo_key, issue_id)")
    conn.commit()
    with pytest.raises(RuntimeError, match="列/前缀不一致"):
        mig.ensure_event_skipped_lookup_indexes()


def test_verify_fails_when_index_missing(conn):
    mig.ensure_event_skipped_lookup_indexes()
    conn.execute("DROP INDEX idx_event_skipped_repo_issue_event_type")
    conn.commit()
    with pytest.raises(RuntimeError, match="未在 event_skipped 上建立"):
        mig.verify_event_skipped_lookup_indexes()


def test_verify_rejects_wrong_shape(conn):
    mig.ensure_event_skipped_lookup_indexes()
    conn.execute("DROP INDEX idx_event_skipped_repo_issue_reason")
    conn.execute(
        "CREATE INDEX idx_event_skipped_repo_issue_reason "
        "ON event_skipped(repo_key, issue_id)")
    conn.commit()
    with pytest.raises(RuntimeError, match="列/前缀不符"):
        mig.verify_event_skipped_lookup_indexes()


def test_mysql_indexes_keep_prefix_lengths():
    decls = {spec["name"]: spec for spec in mig._INDEXES}
    p = mig.TEXT_INDEX_PREFIX
    for name, spec in decls.items():
        for col in ("repo_key", "issue_id"):
            assert f"{col}({p})" in spec["mysql"]
        assert spec["mysql_shape"][-1] == ("id", None)
    assert f"reason({p})" in decls["idx_event_skipped_repo_issue_reason"]["mysql"]
    assert f"event_type({p})" in decls["idx_event_skipped_repo_issue_event_type"]["mysql"]
    assert decls["idx_event_skipped_repo_issue_reason"]["mysql_shape"] == (
        ("repo_key", p), ("issue_id", p), ("reason", p), ("id", None))
    assert decls["idx_event_skipped_repo_issue_event_type"]["mysql_shape"] == (
        ("repo_key", p), ("issue_id", p), ("event_type", p), ("id", None))


def test_registered_and_stamped_through_executor(conn):
    conn.execute(
        "CREATE TABLE grape_t_schema_migrations ("
        "version TEXT PRIMARY KEY, name TEXT, kind TEXT, applied_at TEXT, "
        "duration_ms INTEGER DEFAULT 0, checksum TEXT DEFAULT '')")
    conn.commit()

    from src.api import db_setup as ds
    registered = {m.version: m for m in ds._MIGRATIONS}.get(VERSION)
    assert registered is not None
    assert registered.name == NAME
    assert registered.kind == "safe"
    assert tuple(registered.domains) == ("runtime",)
    assert callable(registered.post_check)

    ds._run_migrations_with_conn(conn, registry=[registered])
    assert _index_shape(conn, "idx_event_skipped_repo_issue_reason") == (
        "repo_key", "issue_id", "reason", "id")
    assert conn.execute(
        "SELECT COUNT(*) FROM grape_t_schema_migrations WHERE version=?",
        (VERSION,)).fetchone()[0] == 1
    ds._run_migrations_with_conn(conn, registry=[registered])
    assert conn.execute(
        "SELECT COUNT(*) FROM grape_t_schema_migrations WHERE version=?",
        (VERSION,)).fetchone()[0] == 1