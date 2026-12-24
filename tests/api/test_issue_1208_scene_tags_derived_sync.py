import datetime as _dt
import json
import sqlite3
import threading

import pytest


@pytest.fixture()
def scene_db(monkeypatch):
    c = sqlite3.connect(":memory:", check_same_thread=False)
    c.executescript("""
    CREATE TABLE agent_runtimes (
        id INTEGER PRIMARY KEY, name TEXT DEFAULT '', credential_id INTEGER DEFAULT 0,
        scope TEXT DEFAULT 'global', owner_id TEXT DEFAULT '', owner_name TEXT DEFAULT '', repo_key TEXT DEFAULT '',
        status TEXT DEFAULT 'online', healthy INTEGER DEFAULT 1, installed INTEGER DEFAULT 1,
        last_seen_at TEXT, scene_tags TEXT DEFAULT '["default"]', role_tags TEXT DEFAULT '',
        agent_tags TEXT DEFAULT '', engine_uid VARCHAR(36) DEFAULT NULL, org_id INTEGER DEFAULT 0,
        host_name TEXT DEFAULT '', last_ip TEXT DEFAULT '', device_name TEXT DEFAULT '',
        runtime_info TEXT DEFAULT ''
    );
    CREATE TABLE runtime_credentials (
        id INTEGER PRIMARY KEY, scope TEXT DEFAULT 'global', owner_id TEXT DEFAULT '',
        owner_name TEXT DEFAULT '', device_name TEXT DEFAULT '', status TEXT DEFAULT 'active'
    );
    CREATE TABLE engine_capabilities (
        runtime_id INTEGER, tag TEXT, max_concurrent INTEGER DEFAULT 4,
        priority INTEGER DEFAULT 50, enabled INTEGER DEFAULT 1,
        created_at TEXT DEFAULT '', updated_at TEXT DEFAULT '',
        engine_uid VARCHAR(36) DEFAULT NULL
    );
    """)
    import src.kernel.session_manager as sm
    lock = threading.RLock()
    monkeypatch.setattr(sm, "db", c)
    monkeypatch.setattr(sm, "db_lock", lock)
    import src.domains.runtime.routes.runtime as _rt
    import src.domains.mgmt.routes.scenes as _sc
    for _m in (_rt, _sc):
        if hasattr(_m, "db"):
            monkeypatch.setattr(_m, "db", c)
        if hasattr(_m, "db_lock"):
            monkeypatch.setattr(_m, "db_lock", lock)
    yield c
    c.close()


def _mk_engine(c, rid, name, cred, scope, owner="", status="online",
               scene_tags='["default"]', caps=("all",)):
    seen = _dt.datetime.now(_dt.timezone.utc).isoformat()
    if cred:
        c.execute("INSERT INTO runtime_credentials (id, scope, owner_id, status) VALUES (?,?,?,'active')",
                  (cred, scope, owner))
    c.execute("INSERT INTO agent_runtimes (id, name, credential_id, scope, owner_id, status, healthy, "
              "installed, last_seen_at, scene_tags, agent_tags) "
              "VALUES (?,?,?,?,?,?,1,1,?,?,?)",
              (rid, name, cred, scope, owner, status, seen, scene_tags, '["all"]'))
    for t in caps:
        c.execute("INSERT INTO engine_capabilities (runtime_id, tag, enabled) VALUES (?,?,1)", (rid, t))
    from src.domains.runtime.engine.agent_tags import sync_derived_agent_tags
    sync_derived_agent_tags(c.cursor(), rid, name, scope, scene_tags)


def _save(c, rid, scenes):
    from src.domains.runtime.routes.runtime import SceneTagsBody, set_runtime_scene_tags
    return set_runtime_scene_tags(rid, SceneTagsBody(scene_tags=scenes),
                                  user={"id": 0, "auth_type": "session_token"})


def _scene_caps(c, rid):
    return sorted(t for (t,) in c.execute(
        "SELECT tag FROM engine_capabilities WHERE runtime_id=? AND enabled=1 AND tag LIKE 'scene:%'", (rid,)))


def _preview_hit(rid, scene, scope="repo", repo="o/r"):
    from src.domains.runtime.engine.engine_select import selector_candidate_engines
    selector = {"tags": ["scene:" + scene]}
    matched, _dropped = selector_candidate_engines(selector, "coding", repo_key="gitcode:" + repo,
                                                  user_id=0)
    return rid in {m["runtime_id"] for m in matched}


def test_scene_tag_save_immediately_syncs_derived_tags(scene_db):
    _mk_engine(scene_db, 1, "opencode", 7, "repo", "o/r")
    assert _scene_caps(scene_db, 1) == ["scene:default"]

    _save(scene_db, 1, ["default", "blog-publish"])

    assert _scene_caps(scene_db, 1) == ["scene:blog-publish", "scene:default"]
    snap = json.loads(scene_db.execute(
        "SELECT agent_tags FROM agent_runtimes WHERE id=1").fetchone()[0])
    assert "scene:blog-publish" in snap and "scene:default" in snap
    assert _preview_hit(1, "blog-publish") is True


def test_scene_tag_removal_drops_derived_row(scene_db):
    _mk_engine(scene_db, 1, "opencode", 7, "repo", "o/r", scene_tags='["default","blog-publish"]')
    assert _preview_hit(1, "blog-publish") is True

    _save(scene_db, 1, ["default"])

    assert _scene_caps(scene_db, 1) == ["scene:default"]
    assert _preview_hit(1, "blog-publish") is False


def test_remote_engine_derives_credential_scope(scene_db):
    _mk_engine(scene_db, 2, "hermes", 9, "repo", "o/r", status="online")

    _save(scene_db, 2, ["default", "blog-publish"])

    tags = sorted(t for (t,) in scene_db.execute(
        "SELECT tag FROM engine_capabilities WHERE runtime_id=2 AND tag LIKE '%:%'"))
    assert "scope:repo" in tags and "scope:global" not in tags
    assert "scene:blog-publish" in tags


def test_empty_scene_list_falls_back_to_default(scene_db):
    _mk_engine(scene_db, 3, "opencode", 7, "repo", "o/r")

    _save(scene_db, 3, [])

    assert _scene_caps(scene_db, 3) == ["scene:default"]
    assert json.loads(scene_db.execute(
        "SELECT scene_tags FROM agent_runtimes WHERE id=3").fetchone()[0]) == ["default"]


def test_repeated_sync_with_unique_key_is_idempotent_and_silent(scene_db, caplog):
    import logging

    from src.domains.runtime.engine.agent_tags import sync_derived_agent_tags

    scene_db.execute("CREATE UNIQUE INDEX ux_ec_runtime_tag "
                     "ON engine_capabilities(runtime_id, tag)")
    _mk_engine(scene_db, 4, "opencode", 7, "repo", "o/r")
    caplog.set_level(logging.WARNING)
    for _ in range(3):
        sync_derived_agent_tags(scene_db.cursor(), 4, "opencode", "repo",
                                '["default", "default"]')
    dup = scene_db.execute(
        "SELECT tag, COUNT(*) FROM engine_capabilities WHERE runtime_id=4 "
        "GROUP BY tag HAVING COUNT(*) > 1").fetchall()
    assert dup == [], f"重复派生行: {dup}"
    assert "Duplicate entry" not in caplog.text
    assert "UNIQUE constraint" not in caplog.text
    assert "sync_derived_agent_tags failed" not in caplog.text
    assert scene_db.execute(
        "SELECT COUNT(*) FROM engine_capabilities WHERE runtime_id=4 AND tag='all'"
    ).fetchone()[0] == 1
    assert _scene_caps(scene_db, 4) == ["scene:default"]
