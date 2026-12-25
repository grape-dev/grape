import sqlite3
import threading

import pytest


@pytest.fixture()
def save_db(monkeypatch):
    c = sqlite3.connect(":memory:", check_same_thread=False)
    c.executescript("""
    CREATE TABLE devops_pipeline_scene (
        id INTEGER PRIMARY KEY AUTOINCREMENT, scene_id TEXT, name TEXT DEFAULT '',
        description TEXT DEFAULT '', nodes_json TEXT DEFAULT '[]', onboarding TEXT DEFAULT '',
        is_active INTEGER DEFAULT 1, repo_key TEXT DEFAULT '', updated_at TEXT DEFAULT ''
    );
    CREATE TABLE agent_runtimes (
        id INTEGER PRIMARY KEY, name TEXT DEFAULT '', credential_id INTEGER DEFAULT 0,
        scope TEXT DEFAULT 'global', owner_id TEXT DEFAULT '',
        engine_uid VARCHAR(36) DEFAULT NULL
    );
    CREATE TABLE runtime_credentials (
        id INTEGER PRIMARY KEY, scope TEXT DEFAULT 'global', owner_id TEXT DEFAULT '',
        owner_name TEXT DEFAULT '', status TEXT DEFAULT 'active'
    );
    CREATE TABLE engine_capabilities (runtime_id INTEGER, tag TEXT, enabled INTEGER DEFAULT 1);
    CREATE TABLE managed_repos (repo_key TEXT PRIMARY KEY, dev_scene TEXT DEFAULT '');
    """)
    import src.kernel.session_manager as sm
    monkeypatch.setattr(sm, "db", c)
    monkeypatch.setattr(sm, "db_lock", threading.RLock())
    import src.domains.mgmt.user.db as udb
    monkeypatch.setattr(udb, "db", c)
    monkeypatch.setattr(udb, "db_lock", threading.RLock())
    from src.domains.mgmt import pipeline_config as pc
    monkeypatch.setattr(pc, "_SCENE_CACHE", {})
    yield c
    c.close()


def _validate(nodes):
    from src.domains.mgmt.routes.scenes import _validate_scene_engine_ids
    return _validate_scene_engine_ids(nodes, "gitcode:o/r", "u")


def test_sre_selector_without_scope_rejected(save_db):
    nodes = [{"tag": "sre", "enabled": True,
              "engine_selector": {"tags": ["engine:opencode"]}}]
    with pytest.raises(Exception) as ei:
        _validate(nodes)
    assert getattr(ei.value, "status_code", 0) == 400
    assert "scope:user" in str(getattr(ei.value, "detail", ""))
    assert "scope:repo" in str(getattr(ei.value, "detail", ""))


def test_sre_selector_with_global_scope_rejected(save_db):
    nodes = [{"tag": "sre", "enabled": True,
              "engine_selector": {"tags": ["engine:opencode", "scope:global"]}}]
    with pytest.raises(Exception) as ei:
        _validate(nodes)
    assert getattr(ei.value, "status_code", 0) == 400


@pytest.mark.parametrize("scope_tag", ["scope:user", "scope:repo"])
def test_sre_selector_with_user_or_repo_scope_passes(save_db, scope_tag):
    nodes = [{"tag": "sre", "enabled": True,
              "engine_selector": {"tags": ["engine:opencode", scope_tag]}}]
    _validate(nodes)


def test_sre_disabled_node_not_blocked(save_db):
    nodes = [{"tag": "sre", "enabled": False,
              "engine_selector": {"tags": ["engine:opencode"]}}]
    _validate(nodes)


def test_non_sre_selector_without_scope_still_allowed(save_db):
    nodes = [{"tag": "coding", "enabled": True,
              "engine_selector": {"tags": ["engine:opencode"]}}]
    _validate(nodes)
