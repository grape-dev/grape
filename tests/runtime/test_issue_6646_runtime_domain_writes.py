import json
import sqlite3
import threading

import pytest

_RUNTIME_SCHEMA = """
CREATE TABLE runtime_credentials (
    id INTEGER PRIMARY KEY, scope TEXT DEFAULT 'global', owner_id TEXT DEFAULT '',
    owner_name TEXT DEFAULT '', device_name TEXT DEFAULT '', status TEXT DEFAULT 'active'
);
CREATE TABLE agent_runtimes (
    id INTEGER PRIMARY KEY, name TEXT DEFAULT '', credential_id INTEGER DEFAULT 0,
    scope TEXT DEFAULT 'global', owner_id TEXT DEFAULT '', repo_key TEXT DEFAULT '',
    status TEXT DEFAULT 'online', healthy INTEGER DEFAULT 1, installed INTEGER DEFAULT 1,
    scene_tags TEXT DEFAULT '["default"]', agent_tags TEXT DEFAULT '',
    engine_uid TEXT DEFAULT '', runtime_info TEXT DEFAULT '{}', alias TEXT DEFAULT '',
    local_skills TEXT DEFAULT '', skill_scan_result TEXT DEFAULT '',
    pending_skill_scan INTEGER DEFAULT 0
);
CREATE TABLE engine_capabilities (
    runtime_id INTEGER, tag TEXT, max_concurrent INTEGER DEFAULT 4,
    priority INTEGER DEFAULT 50, enabled INTEGER DEFAULT 1,
    created_at TEXT DEFAULT '', updated_at TEXT DEFAULT '', engine_uid TEXT DEFAULT ''
);
"""

_ACTIONS = ("scene_tags", "alias", "refresh_skills", "skills_report")
_RUNTIME_TABLES = ("agent_runtimes", "engine_capabilities", "runtime_credentials")


class _RecordingCursor:
    def __init__(self, inner, conn):
        self._inner = inner
        self._conn = conn

    def execute(self, sql, params=None):
        self._conn.sql.append(" ".join(sql.split()))
        if params is None:
            self._inner.execute(sql)
        else:
            self._inner.execute(sql, params)
        return self

    def fetchone(self):
        return self._inner.fetchone()

    def fetchall(self):
        return self._inner.fetchall()

    def __getattr__(self, name):
        return getattr(self._inner, name)


class _RecordingConnection:
    def __init__(self, path, autocommit=False):
        self._inner = sqlite3.connect(
            path, check_same_thread=False, isolation_level=None if autocommit else "")
        self.sql = []
        self.commits = 0
        self.closed = False

    def cursor(self, *args, **kwargs):
        return _RecordingCursor(self._inner.cursor(*args, **kwargs), self)

    def commit(self):
        self.commits += 1
        self._inner.commit()

    def close(self):
        self.closed = True
        self._inner.close()

    def __getattr__(self, name):
        return getattr(self._inner, name)


def _seed(conn):
    conn.executescript(_RUNTIME_SCHEMA)
    conn.execute(
        "INSERT INTO runtime_credentials (id, scope, owner_id, status) "
        "VALUES (7, 'repo', 'o/r', 'active')")
    conn.execute(
        "INSERT INTO agent_runtimes (id, name, credential_id, scope, owner_id, repo_key, "
        "status, healthy, installed, scene_tags, agent_tags, engine_uid, runtime_info) "
        "VALUES (1, 'opencode', 7, 'global', '', '', 'online', 1, 1, '[\"default\"]', '', '', "
        "'{\"engine_type\":\"opencode\"}')")
    conn.execute(
        "INSERT INTO engine_capabilities (runtime_id, tag, enabled) VALUES (1, 'all', 1)")
    conn.commit()


def _call(action):
    from src.domains.runtime.routes.runtime import (
        AliasBody,
        SceneTagsBody,
        runtime_refresh_skills,
        runtime_skills_report,
        set_runtime_alias,
        set_runtime_scene_tags,
    )
    user = {"id": 0, "auth_type": "session_token"}
    if action == "scene_tags":
        return set_runtime_scene_tags(
            1, SceneTagsBody(scene_tags=["default", "blog-publish"]), user=user)
    if action == "alias":
        return set_runtime_alias(1, AliasBody(alias="opencode-renamed"), user=user)
    if action == "refresh_skills":
        return runtime_refresh_skills(1, force=False, user=user)
    return runtime_skills_report(
        1, {"skills": [{"name": "demo", "description": "demo skill"}]}, credential_id=7)


def _assert_state(conn, action):
    if action == "scene_tags":
        row = conn.execute(
            "SELECT scene_tags, agent_tags FROM agent_runtimes WHERE id=1").fetchone()
        assert json.loads(row[0]) == ["default", "blog-publish"]
        snapshot = json.loads(row[1])
        assert "scene:blog-publish" in snapshot and "scene:default" in snapshot
        scene_caps = sorted(
            tag for (tag,) in conn.execute(
                "SELECT tag FROM engine_capabilities WHERE runtime_id=1 "
                "AND tag LIKE 'scene:%'").fetchall())
        assert scene_caps == ["scene:blog-publish", "scene:default"]
    elif action == "alias":
        row = conn.execute("SELECT alias FROM agent_runtimes WHERE id=1").fetchone()
        assert row[0] == "opencode-renamed"
    elif action == "refresh_skills":
        row = conn.execute(
            "SELECT pending_skill_scan FROM agent_runtimes WHERE id=1").fetchone()
        assert row[0] == 1
    else:
        row = conn.execute(
            "SELECT local_skills, skill_scan_result, pending_skill_scan "
            "FROM agent_runtimes WHERE id=1").fetchone()
        assert json.loads(row[0]) == ["demo"]
        assert json.loads(row[1])[0]["name"] == "demo"
        assert row[2] == 0


def _is_runtime_sql(sql):
    return any(table in sql for table in _RUNTIME_TABLES)


@pytest.fixture
def split_dsn(monkeypatch, tmp_path):
    runtime_path = tmp_path / "runtime.db"
    seed_conn = sqlite3.connect(runtime_path)
    try:
        _seed(seed_conn)
    finally:
        seed_conn.close()

    mgmt = _RecordingConnection(tmp_path / "mgmt.db")
    runtime_connections = []
    lock = threading.RLock()
    import src.domains.runtime.routes.runtime as rt
    import src.kernel.session_manager as sm

    monkeypatch.setattr(sm, "db", mgmt, raising=False)
    monkeypatch.setattr(sm, "db_lock", lock, raising=False)
    monkeypatch.setattr(rt, "db", mgmt, raising=False)
    monkeypatch.setattr(rt, "db_lock", lock, raising=False)
    monkeypatch.setattr(rt._dbreg, "uses_own_dsn", lambda domain: domain == "runtime")

    def _new_connection(domain, autocommit=True):
        assert domain == "runtime"
        assert autocommit is True
        conn = _RecordingConnection(runtime_path, autocommit=autocommit)
        runtime_connections.append(conn)
        return conn

    monkeypatch.setattr(rt._dbreg, "new_connection", _new_connection)
    yield mgmt, runtime_path, runtime_connections
    for conn in runtime_connections:
        if not conn.closed:
            conn.close()
    mgmt.close()


@pytest.fixture
def single_db(monkeypatch):
    conn = _RecordingConnection(":memory:")
    _seed(conn)
    conn.commits = 0
    lock = threading.RLock()
    import src.domains.runtime.routes.runtime as rt
    import src.kernel.session_manager as sm

    monkeypatch.setattr(sm, "db", conn, raising=False)
    monkeypatch.setattr(sm, "db_lock", lock, raising=False)
    monkeypatch.setattr(rt, "db", conn, raising=False)
    monkeypatch.setattr(rt, "db_lock", lock, raising=False)
    monkeypatch.setattr(rt._dbreg, "uses_own_dsn", lambda domain: False)

    def _unexpected_connection(*args, **kwargs):
        raise AssertionError("single-DB topology must not open a domain connection")

    monkeypatch.setattr(rt._dbreg, "new_connection", _unexpected_connection)
    yield conn
    conn.close()


@pytest.mark.parametrize("action", _ACTIONS)
def test_runtime_domain_writes_use_runtime_connection(split_dsn, action):
    mgmt, runtime_path, runtime_connections = split_dsn

    _call(action)

    assert runtime_connections
    assert all(conn.closed for conn in runtime_connections)
    runtime_sql = [sql for conn in runtime_connections for sql in conn.sql]
    assert runtime_sql and all(_is_runtime_sql(sql) for sql in runtime_sql)
    assert not any(_is_runtime_sql(sql) for sql in mgmt.sql)
    assert mgmt.commits == 0

    if action == "scene_tags":
        assert len(runtime_connections) == 1
        assert any("UPDATE agent_runtimes SET scene_tags" in sql for sql in runtime_sql)
        assert any("engine_capabilities" in sql for sql in runtime_sql)
        assert any("UPDATE agent_runtimes SET agent_tags" in sql for sql in runtime_sql)
    elif action == "alias":
        assert any("UPDATE agent_runtimes SET alias" in sql for sql in runtime_sql)
    elif action == "refresh_skills":
        assert any("UPDATE agent_runtimes SET pending_skill_scan=1" in sql
                   for sql in runtime_sql)
    else:
        assert any("UPDATE agent_runtimes SET local_skills" in sql for sql in runtime_sql)

    check_conn = sqlite3.connect(runtime_path)
    try:
        _assert_state(check_conn, action)
    finally:
        check_conn.close()


@pytest.mark.parametrize("action", _ACTIONS)
def test_single_db_runtime_writes_commit_on_primary(single_db, action):
    _call(action)

    assert single_db.commits == 1
    assert not single_db.closed
    _assert_state(single_db, action)
