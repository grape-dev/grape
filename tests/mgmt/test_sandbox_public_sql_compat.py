from __future__ import annotations

import contextlib
import sqlite3

from src.domains.mgmt import public as mgmt_public


def _patch_sqlite(monkeypatch):
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE grape_accounts (id TEXT PRIMARY KEY, username TEXT)")
    conn.execute(
        "CREATE TABLE grape_t_sandbox_provider_config ("
        "id TEXT PRIMARY KEY, platform TEXT, runtime_credential_id INTEGER, "
        "provider_uid TEXT, endpoint TEXT, api_key_enc TEXT, extra_config TEXT, "
        "max_sandboxes INTEGER)"
    )
    conn.execute(
        "INSERT INTO grape_accounts (id, username) VALUES ('1', 'alice'), ('2', 'bob')"
    )
    conn.execute(
        "INSERT INTO grape_t_sandbox_provider_config "
        "(id, platform, runtime_credential_id, provider_uid, endpoint, api_key_enc, "
        "extra_config, max_sandboxes) VALUES "
        "('p1', 'cubesandbox', 9, 'uid-9', 'https://cube.test', '', '{}', 5)"
    )
    monkeypatch.setattr(
        mgmt_public.db_registry,
        "cursor_for",
        lambda domain, write=False: contextlib.nullcontext(conn.cursor()),
    )
    return conn


def test_public_primitives_use_sqlite_compatible_placeholders(monkeypatch):
    conn = _patch_sqlite(monkeypatch)
    try:
        assert mgmt_public.usernames_by_ids(["1", "2"]) == {"1": "alice", "2": "bob"}
        assert mgmt_public.sandbox_provider_credential_ids(["p1"]) == {"p1": 9}
        assert mgmt_public.sandbox_provider_platform("p1") == "cubesandbox"
        assert mgmt_public.sandbox_provider_uid("p1") == "uid-9"
        assert mgmt_public.sandbox_provider_credential_id("p1") == 9
        kill_cfg = mgmt_public.sandbox_provider_kill_config("p1")
        assert kill_cfg["platform"] == "cubesandbox"
        assert kill_cfg["provider_id"] == "p1"
    finally:
        conn.close()


def test_mysql_translate_sql_keeps_qmark_queries_valid():
    from src.kernel.mysql_compat import translate_sql
    assert "id IN (%s,%s)" in translate_sql(
        "SELECT id, username FROM grape_accounts WHERE id IN (?,?)")
    assert "WHERE id=%s" in translate_sql(
        "SELECT platform FROM grape_t_sandbox_provider_config WHERE id=?")