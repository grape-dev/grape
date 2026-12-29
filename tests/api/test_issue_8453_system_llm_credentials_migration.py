import sqlite3

import pytest

from src.api import db_setup as D

VERSION = "202612290003"
NAME = "ensure-system-llm-credentials-table"
TABLE = "grape_t_system_llm_credentials"


def _stamped_conn():
    conn = sqlite3.connect(":memory:")
    conn.execute(D._SCHEMA_MIGRATIONS_DDL)
    conn.execute(
        "INSERT INTO grape_t_schema_migrations (version, name, kind, applied_at) "
        "VALUES (?, ?, 'safe', '2026-11-11 00:00:00')",
        ("202611110007", "issue-sandbox-control-plane-schema"))
    conn.commit()
    return conn


def _table_exists(conn):
    return bool(conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (TABLE,)).fetchone())


def _ledger(conn, version=VERSION):
    return conn.execute(
        "SELECT name FROM grape_t_schema_migrations WHERE version=?", (version,)).fetchone()


def test_migration_is_registered_later_than_stamped_control_plane():
    by_version = {m.version: m for m in D._MIGRATIONS}
    mig = by_version.get(VERSION)
    assert mig is not None
    assert mig.name == NAME
    assert mig.domains == ("mgmt",)
    assert callable(mig.post_check)
    assert VERSION > "202611110007"


def test_stamped_db_upgrade_creates_table_and_select_llm_cred_works(monkeypatch):
    from src.kernel import session_manager as sm
    from src.domains.runtime.agents.sandbox.llm_cred_selector import select_llm_cred_ex

    conn = _stamped_conn()
    monkeypatch.setattr(sm, "db", conn)
    mig = next(m for m in D._MIGRATIONS if m.version == VERSION)
    D._run_migrations_with_conn(conn, registry=[mig])

    assert _table_exists(conn)
    assert _ledger(conn) == (NAME,)
    conn.execute(
        "INSERT INTO grape_t_system_llm_credentials "
        "(id, engine_type, provider, api_key_enc, base_url, model, enabled) "
        "VALUES ('c1', 'common', 'openai', '', '', 'gpt-4o', 1)")
    conn.commit()

    def _system_row(engine_type="common"):
        row = conn.execute(
            "SELECT provider, api_key_enc, base_url, model FROM "
            "grape_t_system_llm_credentials WHERE engine_type=? AND enabled=1 LIMIT 1",
            (engine_type,)).fetchone()
        return tuple(row) if row else ()

    monkeypatch.setattr("src.domains.mgmt.public.system_llm_credential_row", _system_row)
    row, source = select_llm_cred_ex(conn.cursor(), 1, "hermes", mode="global")
    assert source == "system"
    assert row[0] == "openai"
    assert row[3] == "gpt-4o"


def test_startup_self_heal_recreates_missing_table_idempotently(monkeypatch):
    from src.kernel import session_manager as sm

    conn = _stamped_conn()
    conn.execute(
        "INSERT INTO grape_t_schema_migrations (version, name, kind, applied_at) "
        "VALUES (?, ?, 'safe', '2026-12-29 00:00:00')", (VERSION, NAME))
    conn.commit()
    monkeypatch.setattr(sm, "db", conn)

    D._self_heal_system_llm_credentials_table(conn=conn)
    assert _table_exists(conn)
    conn.execute(
        "INSERT INTO grape_t_system_llm_credentials "
        "(id, engine_type, provider, api_key_enc, base_url, model, enabled) "
        "VALUES ('c1', 'common', 'openai', '', '', 'gpt-4o', 1)")
    conn.commit()

    D._self_heal_system_llm_credentials_table(conn=conn)
    assert conn.execute(
        "SELECT provider FROM grape_t_system_llm_credentials WHERE id='c1'").fetchone() == ("openai",)


def test_verify_table_skips_when_table_owned_by_other_domain(monkeypatch):
    mig = next(m for m in D._MIGRATIONS if m.version == VERSION)
    conn = _stamped_conn()
    monkeypatch.setattr(D, "_owned_skip", lambda *a, **k: True)
    mig.post_check(conn=conn)


def test_verify_table_raises_when_owned_and_table_missing(monkeypatch):
    mig = next(m for m in D._MIGRATIONS if m.version == VERSION)
    conn = _stamped_conn()
    monkeypatch.setattr(D, "_owned_skip", lambda *a, **k: False)
    with pytest.raises(RuntimeError):
        mig.post_check(conn=conn)
