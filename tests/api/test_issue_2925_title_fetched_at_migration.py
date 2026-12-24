import contextlib
import sqlite3

import pytest

import src.api.db_setup as db_setup


def _cols(conn):
    return [r[1] for r in conn.execute("PRAGMA table_info(issue)").fetchall()]


@pytest.fixture
def conn(tmp_path, monkeypatch):
    c = sqlite3.connect(str(tmp_path / "issue_2925_migration.db"))
    c.execute(
        "CREATE TABLE issue ("
        "id INTEGER PRIMARY KEY, repo_key TEXT, issue_number INTEGER, title TEXT)")
    c.commit()
    monkeypatch.setattr(db_setup, "db", c)
    monkeypatch.setattr(db_setup, "db_lock", contextlib.nullcontext())
    monkeypatch.setattr(db_setup, "_owned_skip", lambda *a, **k: False)
    yield c
    c.close()


def test_migration_creates_title_fetched_at(conn):
    assert "title_fetched_at" not in _cols(conn)
    db_setup._fn_add_issue_title_fetched_at()
    assert "title_fetched_at" in _cols(conn)


def test_migration_is_idempotent(conn):
    db_setup._fn_add_issue_title_fetched_at()
    db_setup._fn_add_issue_title_fetched_at()
    assert _cols(conn).count("title_fetched_at") == 1


def test_migration_strict_failure_raises_and_does_not_stamp(conn, monkeypatch):
    calls = []

    def _boom(c, tbl, col, ddl, **kw):
        calls.append((tbl, col, kw.get("strict")))
        raise RuntimeError("ensure column failed")

    monkeypatch.setattr(db_setup, "_ensure_column", _boom)
    with pytest.raises(RuntimeError):
        db_setup._fn_add_issue_title_fetched_at()

    assert calls == [("issue", "title_fetched_at", True)]
    assert "title_fetched_at" not in _cols(conn)
