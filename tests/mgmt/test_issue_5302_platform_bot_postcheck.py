from __future__ import annotations

import json
import sqlite3

import pytest

from src.api import db_setup as ds

SNAPSHOT_KEY = "platform_bot_seed_rollback_v1"


@pytest.fixture
def conn(monkeypatch):
    c = sqlite3.connect(":memory:")
    c.executescript("""
    CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
    CREATE TABLE grape_t_repo_platforms (
        provider TEXT PRIMARY KEY,
        bot_username TEXT NOT NULL DEFAULT '',
        bot_token_enc TEXT NOT NULL DEFAULT '',
        updated_at TEXT
    );
    """)
    monkeypatch.setattr(ds, "_migration_conn", lambda domain, default=None: c)
    return c


def _seed(conn, provider, username, token_enc):
    conn.execute(
        "INSERT INTO grape_t_repo_platforms(provider,bot_username,bot_token_enc,updated_at)"
        " VALUES (?,?,?, '2026-12-01 00:00:00')", (provider, username, token_enc))
    conn.commit()


def _meta(conn, key, value):
    conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES (?,?)", (key, value))
    conn.commit()


def test_postcheck_passes_on_existing_upgraded_row(conn):
    _seed(conn, "gitee", "gitee_bot", "enc:v1:kid:nonce:cipher")
    _meta(conn, "global_bot_gitee_username", "gitee_bot")
    _meta(conn, "global_bot_gitee_token", "plain-token-abc")

    ds._fn_seed_platform_bot_from_meta()
    ds._postcheck_seed_platform_bot_from_meta()

    snapshot = json.loads(
        conn.execute("SELECT value FROM meta WHERE key=?", (SNAPSHOT_KEY,)).fetchone()[0])
    assert snapshot["gitee"]["bot_username"] == "gitee_bot"
    assert "plain-token-abc" not in json.dumps(snapshot)


def test_postcheck_passes_when_row_was_empty(conn):
    _seed(conn, "gitee", "", "")
    _meta(conn, "global_bot_gitee_username", "gitee_bot")
    _meta(conn, "global_bot_gitee_token", "plain-token-abc")

    ds._fn_seed_platform_bot_from_meta()
    ds._postcheck_seed_platform_bot_from_meta()

    row = conn.execute(
        "SELECT bot_username, bot_token_enc FROM grape_t_repo_platforms"
        " WHERE provider='gitee'").fetchone()
    assert row[0] == "gitee_bot"
    assert row[1] and row[1] != "plain-token-abc"
    snapshot_raw = conn.execute(
        "SELECT value FROM meta WHERE key=?", (SNAPSHOT_KEY,)).fetchone()[0]
    assert "plain-token-abc" not in snapshot_raw


def test_postcheck_still_rejects_snapshot_with_plaintext_token(conn):
    _seed(conn, "gitee", "", "")
    _meta(conn, "global_bot_gitee_username", "gitee_bot")
    _meta(conn, "global_bot_gitee_token", "plain-token-abc")

    ds._fn_seed_platform_bot_from_meta()
    snapshot = json.loads(
        conn.execute("SELECT value FROM meta WHERE key=?", (SNAPSHOT_KEY,)).fetchone()[0])
    snapshot["gitee"]["meta_keys"].append("plain-token-abc")
    _meta(conn, SNAPSHOT_KEY, json.dumps(snapshot))

    with pytest.raises(RuntimeError) as excinfo:
        ds._postcheck_seed_platform_bot_from_meta()
    assert "明文令牌" in str(excinfo.value)


def test_backfill_is_idempotent_and_keeps_existing_values(conn):
    _seed(conn, "gitee", "gitee_bot", "enc:v1:kid:nonce:cipher")
    _meta(conn, "global_bot_gitee_username", "gitee_bot")
    _meta(conn, "global_bot_gitee_token", "plain-token-abc")

    ds._fn_seed_platform_bot_from_meta()
    first = conn.execute("SELECT value FROM meta WHERE key=?", (SNAPSHOT_KEY,)).fetchone()[0]
    ds._fn_seed_platform_bot_from_meta()
    second = conn.execute("SELECT value FROM meta WHERE key=?", (SNAPSHOT_KEY,)).fetchone()[0]
    row = conn.execute(
        "SELECT bot_username, bot_token_enc FROM grape_t_repo_platforms"
        " WHERE provider='gitee'").fetchone()

    assert row == ("gitee_bot", "enc:v1:kid:nonce:cipher")
    assert first == second


def test_backfill_platform_bot_logs_seeded_fields(monkeypatch, caplog):
    import logging

    import sqlalchemy.orm as sa_orm

    import src.kernel.persistence.engine as engine_mod
    import src.kernel.persistence.repositories_platform_object as repo_mod
    from src.domains.mgmt.user import db as udb

    class _Row:
        bot_token_enc = ""
        bot_username = ""
        bot_token_status = ""

    class _Session:
        def __init__(self, *args, **kwargs):
            self.committed = False

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def commit(self):
            self.committed = True

    monkeypatch.setattr(sa_orm, "Session", _Session)
    monkeypatch.setattr(engine_mod, "get_domain_engine", lambda domain: object())
    monkeypatch.setattr(repo_mod.RepoPlatformRepo, "get", staticmethod(lambda s, provider: _Row()))
    monkeypatch.setattr(udb, "_encrypt_repo_secret", lambda value: "enc")
    udb._global_bot_cache.clear()

    with caplog.at_level(logging.INFO):
        udb._backfill_platform_bot("gitee", token="tok-value", username="gitee_bot")

    messages = [r.getMessage() for r in caplog.records]
    assert any("seeded token,username" in m for m in messages), messages
    assert not any("tok-value" in m for m in messages), messages
