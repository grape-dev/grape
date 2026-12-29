"""Issue #7540 P0: market sync paths never delete existing rows/ids."""
from __future__ import annotations

import json
import sqlite3
import threading

import pytest

from src.domains.mgmt.schema_ddl import _SCENE_MARKET_DDL


@pytest.fixture()
def temp_market_db(tmp_path, monkeypatch):
    path = str(tmp_path / "market7540.db")
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(_SCENE_MARKET_DDL)
    conn.executescript(
        "CREATE TABLE grape_t_plugin ("
        "id TEXT PRIMARY KEY, plugin_name TEXT, display_name TEXT, description TEXT, "
        "version TEXT, category_id INTEGER, author TEXT, scope TEXT, owner_id TEXT, "
        "status TEXT, is_active INTEGER, created_by TEXT, updated_by TEXT, "
        "created_at TEXT, updated_at TEXT, content_hash TEXT, object_key TEXT)")
    conn.executescript(
        "CREATE TABLE grape_t_plugin_category (id INTEGER PRIMARY KEY, name TEXT, is_active INTEGER)")
    conn.execute("INSERT INTO grape_t_plugin_category (id, name, is_active) VALUES (1,'c',1)")
    conn.execute(
        "INSERT INTO scene_market (id, name, source, scope, content_hash) "
        "VALUES (1,'market-one','official','official','old')")
    conn.execute(
        "INSERT INTO scene_market (id, name, source, scope, content_hash) "
        "VALUES (11,'market-eleven','official','official','keep')")
    conn.execute(
        "INSERT INTO grape_t_plugin (id, plugin_name, display_name, description, version, "
        "category_id, author, scope, owner_id, status, is_active) "
        "VALUES ('1','market-one','market-one','d','1.0.0',1,'a','official','','active',1)")
    conn.execute(
        "INSERT INTO grape_t_plugin (id, plugin_name, display_name, description, version, "
        "category_id, author, scope, owner_id, status, is_active) "
        "VALUES ('11','market-eleven','market-eleven','d','1.0.0',1,'a','official','','active',1)")
    conn.commit()
    import src.kernel.session_manager as sm
    monkeypatch.setattr(sm, "db", conn, raising=True)
    monkeypatch.setattr(sm, "db_lock", threading.RLock(), raising=True)
    yield conn
    conn.close()


def test_scene_market_sync_upserts_without_deleting(temp_market_db):
    from src.domains.mgmt.public import upsert_scene_content_any

    out = upsert_scene_content_any("market-one", {
        "content_hash": "new", "display_name": "Market One", "description": "updated"})
    assert out["action"] == "updated" and out["id"] == 1
    rows = temp_market_db.execute(
        "SELECT id, name FROM scene_market WHERE id IN (1,11) ORDER BY id").fetchall()
    assert [(r[0], r[1]) for r in rows] == [(1, "market-one"), (11, "market-eleven")]


def test_plugin_sync_updates_without_deleting(temp_market_db, tmp_path, monkeypatch):
    from src.domains.runtime.storage import plugin_sync

    desc = tmp_path / "plugin-description.json"
    desc.write_text(json.dumps({
        "market-one": {"display_name": "Market One", "description": "updated", "version": "1.1.0"},
    }), encoding="utf-8")
    monkeypatch.setenv("PLUGIN_DESCRIPTION_JSON", str(desc))
    assert plugin_sync.sync_official_plugins_to_db() == 1
    rows = temp_market_db.execute(
        "SELECT id, plugin_name, version FROM grape_t_plugin ORDER BY id").fetchall()
    assert [(r[0], r[1]) for r in rows] == [("1", "market-one"), ("11", "market-eleven")]
