import sqlite3

import pytest


CHANNEL_TABLES = (
    "grape_t_channel_installation",
    "grape_t_channel_chat_session_binding",
    "grape_t_channel_inbound_dedup",
    "grape_t_channel_sender_identity",
    "grape_t_channel_outbound_card",
    "grape_t_channel_lease",
    "grape_t_channel_inbound_message",
)


def test_channel_ddl_lives_in_mgmt_domain():
    from src.domains.mgmt.schema_ddl import CHANNEL_TABLE_DDL
    names = [n for n, _ in CHANNEL_TABLE_DDL]
    assert list(names) == list(CHANNEL_TABLES)
    for _name, ddl in CHANNEL_TABLE_DDL:
        assert "CREATE TABLE IF NOT EXISTS" in ddl


def test_channel_tables_registered_in_new_tables():
    from src.api import db_setup
    registered = {n for n, _ in db_setup._NEW_TABLES}
    missing = set(CHANNEL_TABLES) - registered
    assert not missing, f"渠道表未进入 _NEW_TABLES: {missing}"


def test_migration_001_reuses_owner_ddl():
    import pathlib
    src = (pathlib.Path(__file__).resolve().parents[2]
           / "scripts" / "migrations" / "001_channel_tables.py").read_text(encoding="utf-8")
    assert "CHANNEL_TABLE_DDL" in src
    assert "CREATE TABLE IF NOT EXISTS" not in src, "001 仍有内联 DDL"


def test_repo_credentials_ddl_lives_in_insight_domain():
    from src.api import db_setup
    from src.domains.insight.schema_ddl import _REPO_CREDENTIALS_DDL
    assert "grape_t_repo_credentials" in _REPO_CREDENTIALS_DDL
    import inspect
    body = inspect.getsource(db_setup._fn_create_repo_credentials_table)
    assert "_REPO_CREDENTIALS_DDL" in body
    assert "CREATE TABLE IF NOT EXISTS grape_t_repo_credentials" not in body


def test_ensure_channel_tables_creates_all_in_sqlite():
    import importlib.util
    import pathlib
    path = (pathlib.Path(__file__).resolve().parents[2]
            / "scripts" / "migrations" / "001_channel_tables.py")
    spec = importlib.util.spec_from_file_location("mig001_probe", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    conn = sqlite3.connect(":memory:")
    mod.ensure_channel_tables(conn)
    got = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    assert set(CHANNEL_TABLES) <= got
    cols = [r[1] for r in conn.execute("PRAGMA table_info(grape_t_channel_lease)")]
    assert "lease_token" in cols and "lease_expires_at" in cols


@pytest.mark.parametrize("db_name,expected", [
    ("grape_mgmt_db", "mgmt"),
    ("grape_stage_runtime", "runtime"),
    ("grape_stage_insight", "insight"),
    ("grape_ljt_db", None),
    ("", None),
])
def test_db_name_domain(monkeypatch, db_name, expected):
    from src.kernel import table_ownership as to
    monkeypatch.setenv("DEVOPS_DB_NAME", db_name)
    assert to.db_name_domain() == expected
