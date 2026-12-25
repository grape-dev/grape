from __future__ import annotations

import importlib.util
import os
import pathlib
import sqlite3

import pytest

import src.api.db_setup as db_setup

_SCRIPT = pathlib.Path(__file__).resolve().parents[2] / "scripts" / "migrations" / \
    "007_normalize_email_semantics.py"


def _load_script():
    spec = importlib.util.spec_from_file_location("mig_007_email_semantics", _SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod



def _make_db(path):
    conn = sqlite3.connect(str(path))
    conn.execute(db_setup._GRAPE_ACCOUNTS_DDL)
    conn.execute("CREATE UNIQUE INDEX uq_active_email ON grape_accounts(email)")
    conn.commit()
    return conn


def _insert(conn, rid, email, status=1, source=None, verified=0, placeholder=0):
    conn.execute(
        "INSERT INTO grape_accounts "
        "(id, username, email, email_source, status, email_verified, "
        " email_is_placeholder) VALUES (?,?,?,?,?,?,?)",
        (rid, f"u{rid}", email, source, status, verified, placeholder))
    conn.commit()


def _index_sql(conn, name="uq_active_email"):
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='index' AND name=?", (name,)).fetchone()
    return str(row[0]) if row else ""


def _drop_index_if_any(conn, name):
    conn.execute(f"DROP INDEX IF EXISTS {name}")
    conn.commit()


@pytest.fixture
def old_state_db(tmp_path):
    conn = _make_db(tmp_path / "issue3469_old.db")
    _insert(conn, "a1", "active@example.com", status=1, source="user", verified=1)
    _insert(conn, "t4", "gone@example.com", status=4)
    _insert(conn, "t2", "banned@example.com", status=2)
    _insert(conn, "b1", "", status=1)
    yield conn
    conn.close()



def test_migration_resculpts_index_and_frees_tombstone_rows(old_state_db):
    assert "WHERE" not in _index_sql(old_state_db).upper()

    stats = db_setup.migrate_active_email_uniqueness(conn=old_state_db)

    sql_now = _index_sql(old_state_db)
    assert sql_now, "uq_active_email 必须存在"
    assert " WHERE " in f" {sql_now} ".upper(), sql_now
    assert "STATUS IN" in sql_now.upper(), sql_now
    assert stats["dropped_old"] is True
    assert stats["created"] is True
    assert stats["blank_to_null"] == 1

    rows = old_state_db.execute(
        "SELECT name FROM sqlite_master WHERE type='index' AND name='uq_active_email'"
    ).fetchall()
    assert len(rows) == 1

    assert old_state_db.execute(
        "SELECT COUNT(*) FROM grape_accounts WHERE email = ''").fetchone()[0] == 0
    blank_row = old_state_db.execute(
        "SELECT email, email_is_placeholder FROM grape_accounts WHERE id='b1'").fetchone()
    assert blank_row[0] is None

    _insert(old_state_db, "n1", "gone@example.com", status=1)
    assert old_state_db.execute(
        "SELECT COUNT(*) FROM grape_accounts WHERE email='gone@example.com'").fetchone()[0] == 2
    _insert(old_state_db, "n2", "banned@example.com", status=1)

    with pytest.raises(sqlite3.IntegrityError):
        old_state_db.execute(
            "INSERT INTO grape_accounts (id, username, email, status) "
            "VALUES ('dup', 'dup', 'active@example.com', 1)")
    old_state_db.execute(
        "INSERT INTO grape_accounts (id, username, email, status) "
        "VALUES ('v3', 'v3', 'pending@example.com', 3)")
    old_state_db.commit()
    with pytest.raises(sqlite3.IntegrityError):
        old_state_db.execute(
            "INSERT INTO grape_accounts (id, username, email, status) "
            "VALUES ('v3b', 'v3b', 'pending@example.com', 1)")


def test_migration_is_idempotent(old_state_db):
    db_setup.migrate_active_email_uniqueness(conn=old_state_db)
    sql_first = _index_sql(old_state_db)

    stats2 = db_setup.migrate_active_email_uniqueness(conn=old_state_db)
    assert stats2["created"] is False
    assert stats2["dropped_old"] is False
    assert stats2["blank_to_null"] == 0
    assert stats2["already_ok"] is True
    assert _index_sql(old_state_db) == sql_first


def test_fresh_install_index_matches_upgrade_state(tmp_path):
    fresh = sqlite3.connect(str(tmp_path / "fresh.db"))
    fresh.execute(db_setup._GRAPE_ACCOUNTS_DDL)
    from src.domains.mgmt.migrations.active_email_uniqueness import ensure_active_email_index
    ensure_active_email_index(fresh, is_mysql=False)
    fresh.commit()
    fresh_sql = f" {_index_sql(fresh)} ".upper()
    assert " WHERE " in fresh_sql and "STATUS IN" in fresh_sql

    upgraded = _make_db(tmp_path / "upgraded.db")
    db_setup.migrate_active_email_uniqueness(conn=upgraded)
    upgraded_sql = f" {_index_sql(upgraded)} ".upper()
    assert " WHERE " in upgraded_sql and "STATUS IN" in upgraded_sql
    fresh.close()
    upgraded.close()


def test_blank_only_db_needs_no_index_rebuild(tmp_path):
    conn = _make_db(tmp_path / "blank.db")
    _insert(conn, "b1", "", status=4)
    _insert(conn, "b2", None, status=1)
    db_setup.migrate_active_email_uniqueness(conn=conn)
    assert conn.execute(
        "SELECT COUNT(*) FROM grape_accounts WHERE email = ''").fetchone()[0] == 0
    assert _row_email(conn, "b1") is None
    assert "STATUS IN" in _index_sql(conn).upper()
    conn.close()


def _row_email(conn, rid):
    return conn.execute(
        "SELECT email FROM grape_accounts WHERE id=?", (rid,)).fetchone()[0]



class _SilentCreateCursor:

    def __init__(self, real):
        self._real = real
        self.swallowed = 0

    def execute(self, sql, params=None):
        if sql.strip().upper().startswith("CREATE UNIQUE INDEX"):
            self.swallowed += 1
            return self
        if params is None:
            return self._real.execute(sql)
        return self._real.execute(sql, params)

    def fetchone(self):
        return self._real.fetchone()

    def fetchall(self):
        return self._real.fetchall()


class _SilentCreateConn:
    def __init__(self, real):
        self._real = real
        self.cur = _SilentCreateCursor(real.cursor())

    def cursor(self):
        return self.cur

    def commit(self):
        self._real.commit()


def test_silent_index_creation_failure_raises(tmp_path):
    real = _make_db(tmp_path / "silent.db")
    _insert(real, "a1", "active@example.com")
    proxy = _SilentCreateConn(real)

    with pytest.raises(RuntimeError, match="复查失败|创建"):
        db_setup.migrate_active_email_uniqueness(conn=proxy)
    assert proxy.cur.swallowed == 1
    assert _index_sql(real) == ""
    real.close()


def test_non_owner_db_raises_non_owner_object(tmp_path):
    conn = sqlite3.connect(str(tmp_path / "no_table.db"))
    with pytest.raises(db_setup._NonOwnerObject):
        db_setup.migrate_active_email_uniqueness(conn=conn)
    conn.close()



@pytest.fixture
def script_db(tmp_path):
    conn = sqlite3.connect(str(tmp_path / "issue3469_n.db"))
    conn.execute(db_setup._GRAPE_ACCOUNTS_DDL)
    conn.commit()
    _insert(conn, "a", None, source=None, placeholder=0)
    _insert(conn, "b", "123+u@users.noreply.github.com", source="oauth", placeholder=0)
    _insert(conn, "c", "未公开邮箱", source="oauth", placeholder=0)
    _insert(conn, "d", "", source=None, placeholder=0)
    _insert(conn, "e", "user@example.com", source="user", verified=0, placeholder=0)
    _insert(conn, "f", "other@example.com", source="oauth", verified=0, placeholder=0)
    _insert(conn, "g", None, source=None, verified=0, placeholder=1)
    yield conn
    conn.close()


def _row(conn, rid):
    return conn.execute(
        "SELECT email, email_source, email_verified, email_is_placeholder "
        "FROM grape_accounts WHERE id=?", (rid,)).fetchone()


def _bak_tables(conn):
    return [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name LIKE 'grape_accounts_bak_%'").fetchall()]


def test_script_dry_run_changes_nothing(script_db, monkeypatch):
    mod = _load_script()
    import src.kernel.session_manager as sm
    monkeypatch.setattr(sm, "db", script_db)
    before = script_db.execute(
        "SELECT id, email, email_verified, email_is_placeholder "
        "FROM grape_accounts ORDER BY id").fetchall()

    assert mod.main([]) == 0

    after = script_db.execute(
        "SELECT id, email, email_verified, email_is_placeholder "
        "FROM grape_accounts ORDER BY id").fetchall()
    assert before == after
    assert _bak_tables(script_db) == []


def test_script_apply_normalizes_and_reports(script_db, monkeypatch):
    mod = _load_script()
    import src.kernel.session_manager as sm
    monkeypatch.setattr(sm, "db", script_db)

    assert mod.main(["--apply"]) == 0

    baks = _bak_tables(script_db)
    assert len(baks) == 1, baks
    assert script_db.execute(f"SELECT COUNT(*) FROM {baks[0]}").fetchone()[0] == 7

    for rid, kept_source in (("b", "oauth"), ("c", "oauth"), ("d", None)):
        email, source, _verified, placeholder = _row(script_db, rid)
        assert email is None, rid
        assert source == kept_source, rid
        assert placeholder == 1, rid
    assert _row(script_db, "a")[3] == 1
    assert _row(script_db, "e")[2] == 1
    assert _row(script_db, "f") == ("other@example.com", "oauth", 1, 0)
    assert _row(script_db, "g") == (None, None, 0, 1)
    assert _row(script_db, "g") == (None, None, 0, 1)

    plan = mod.classify(mod._rows(script_db))
    assert plan["will_null"] == 0
    assert plan["placeholder_fix"] == 0
    assert plan["verify_fix"] == 0


def test_script_apply_is_idempotent(script_db, monkeypatch):
    mod = _load_script()
    import src.kernel.session_manager as sm
    monkeypatch.setattr(sm, "db", script_db)

    assert mod.main(["--apply"]) == 0
    snapshot = script_db.execute(
        "SELECT id, email, email_source, email_verified, email_is_placeholder "
        "FROM grape_accounts ORDER BY id").fetchall()
    first_baks = _bak_tables(script_db)
    assert len(first_baks) == 1

    assert mod.main(["--apply"]) == 0
    assert script_db.execute(
        "SELECT id, email, email_source, email_verified, email_is_placeholder "
        "FROM grape_accounts ORDER BY id").fetchall() == snapshot
    assert _bak_tables(script_db) == first_baks

def test_disabled_account_still_occupies_email(tmp_path):
    conn = _make_db(tmp_path / "disabled.db")
    db_setup.migrate_active_email_uniqueness(conn=conn)
    _insert(conn, "dis-0", "taken@example.com", status=0)
    with pytest.raises(sqlite3.IntegrityError):
        _insert(conn, "dis-1", "taken@example.com", status=1)
    _insert(conn, "rel-2", "taken@example.com", status=2)
    _insert(conn, "rel-4", "taken@example.com", status=4)
    conn.close()
