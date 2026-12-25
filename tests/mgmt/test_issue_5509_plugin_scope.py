import os

os.environ["DEVOPS_DB_PATH"] = os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db")

import pytest
from fastapi.testclient import TestClient

from src.api.deps import require_no_session_token, require_org_member
from src.api.main import app
from src.domains.mgmt.plugins import registry
from src.domains.runtime.engine import plugin_state
from src.kernel.session_manager import db, db_lock

PREFIX = "issue5509-"
REPO_A = "gitcode:issue5509/repo-a"
REPO_B = "gitcode:issue5509/repo-b"


def _manifest(name, version="1.0.0"):
    return {"name": PREFIX + name, "version": version,
            "display_name": name, "description": f"{name} cap"}


def _clean():
    plugin_state.invalidate_plugin_cache()
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_t_plugin_skill WHERE plugin_id IN "
                  "(SELECT id FROM grape_t_plugin_registry WHERE name LIKE ?)",
                  (PREFIX + "%",))
        c.execute("DELETE FROM grape_t_plugin_registry WHERE name LIKE ?",
                  (PREFIX + "%",))
        c.execute("DELETE FROM skill WHERE skill_name LIKE ?", (PREFIX + "%",))
        c.execute("DELETE FROM grape_t_plugin WHERE name LIKE ?", (PREFIX + "%",))
        c.execute("DELETE FROM user_credentials WHERE provider LIKE ?",
                  ("plugin:" + PREFIX + "%",))
        db.commit()


@pytest.fixture(autouse=True)
def _isolation():
    _clean()
    yield
    _clean()
    for dep in (require_no_session_token, require_org_member):
        app.dependency_overrides.pop(dep, None)


def _install(name, scope="org", owner=""):
    out = registry.install_plugin(_manifest(name), scope=scope, owner_id=owner)
    assert out["ok"], out
    return out


def _names(items):
    return [i["name"] for i in items]


class TestRegistryTiers:
    def test_org_visible_to_all_contexts(self):
        _install("org-all", scope="org")
        assert PREFIX + "org-all" in _names(registry.list_plugins())
        assert PREFIX + "org-all" in _names(registry.list_plugins(REPO_A, "u1"))
        assert PREFIX + "org-all" in _names(registry.list_plugins(REPO_B, "u2"))

    def test_repo_visible_only_to_same_repo(self):
        _install("repo-a", scope="repo", owner=REPO_A)
        assert PREFIX + "repo-a" in _names(registry.list_plugins(REPO_A, "u2"))
        assert PREFIX + "repo-a" not in _names(registry.list_plugins(REPO_B, "u2"))
        assert PREFIX + "repo-a" not in _names(registry.list_plugins())
        assert registry.get_plugin(PREFIX + "repo-a", REPO_A, "u2") is not None
        assert registry.get_plugin(PREFIX + "repo-a", REPO_B, "u2") is None

    def test_user_visible_only_to_owner(self):
        _install("user-a", scope="user", owner="u1")
        assert PREFIX + "user-a" in _names(registry.list_plugins(REPO_A, "u1"))
        assert PREFIX + "user-a" not in _names(registry.list_plugins(REPO_A, "u2"))
        assert PREFIX + "user-a" in _names(registry.list_plugins(REPO_B, "u1"))
        assert registry.get_plugin(PREFIX + "user-a", "", "u1") is not None
        assert registry.get_plugin(PREFIX + "user-a", "", "u2") is None

    def test_same_name_repo_and_user_coexist_and_uninstall_one(self):
        _install("same-name", scope="repo", owner=REPO_A)
        _install("same-name", scope="user", owner="u1")
        rows = registry.list_plugins(REPO_A, "u1")
        same = [r for r in rows if r["name"] == PREFIX + "same-name"]
        assert len(same) == 2, same
        preferred = registry.get_plugin(PREFIX + "same-name", REPO_A, "u1")
        assert preferred["scope"] == "user"
        out = registry.uninstall_plugin(PREFIX + "same-name", scope="user", owner_id="u1")
        assert out["ok"], out
        remaining = [r for r in registry.list_plugins(REPO_A, "u1")
                     if r["name"] == PREFIX + "same-name"]
        assert len(remaining) == 1 and remaining[0]["scope"] == "repo"

    def test_uninstall_by_name_removes_all_tiers(self):
        _install("all-tiers", scope="repo", owner=REPO_A)
        _install("all-tiers", scope="user", owner="u1")
        out = registry.uninstall_plugin(PREFIX + "all-tiers")
        assert out["ok"], out
        assert not [r for r in registry.list_plugins(REPO_A, "u1")
                    if r["name"] == PREFIX + "all-tiers"]


class TestPluginStateContext:
    def test_repo_scope_visible_and_user_scope_filtered(self):
        _install("state-org", scope="org")
        _install("state-repo", scope="repo", owner=REPO_A)
        _install("state-user", scope="user", owner="u1")
        names_u1 = _names(plugin_state.get_installed_plugins(REPO_A, user_id="u1"))
        assert PREFIX + "state-org" in names_u1
        assert PREFIX + "state-repo" in names_u1
        assert PREFIX + "state-user" in names_u1
        names_u2 = _names(plugin_state.get_installed_plugins(REPO_A, user_id="u2"))
        assert PREFIX + "state-user" not in names_u2
        names_b = _names(plugin_state.get_installed_plugins(REPO_B, user_id="u1"))
        assert PREFIX + "state-repo" not in names_b
        assert PREFIX + "state-user" in names_b

    def test_cache_key_includes_user_context(self):
        _install("cache-user", scope="user", owner="u1")
        plugin_state.invalidate_plugin_cache()
        assert PREFIX + "cache-user" in _names(
            plugin_state.collect_plugin_capabilities(REPO_A, user_id="u1"))
        assert PREFIX + "cache-user" not in _names(
            plugin_state.collect_plugin_capabilities(REPO_A, user_id="u2"))

    def test_install_and_uninstall_invalidate_capability_cache(self):
        plugin_state.invalidate_plugin_cache()
        assert PREFIX + "cache-install" not in _names(
            plugin_state.collect_plugin_capabilities(REPO_A, user_id="u2"))
        _install("cache-install", scope="repo", owner=REPO_A)
        assert PREFIX + "cache-install" in _names(
            plugin_state.collect_plugin_capabilities(REPO_A, user_id="u2"))
        registry.uninstall_plugin(PREFIX + "cache-install", scope="repo", owner_id=REPO_A)
        assert PREFIX + "cache-install" not in _names(
            plugin_state.collect_plugin_capabilities(REPO_A, user_id="u2"))


class TestVersionSync:
    def test_rollback_version_writeback_to_registry(self):
        _install("sync-ver", scope="user", owner="u1")
        assert registry.sync_installed_version(
            PREFIX + "sync-ver", "user", "u1", "2.0.0") == 1
        assert registry.get_plugin(
            PREFIX + "sync-ver", user_id="u1")["version"] == "2.0.0"


def _seed_member(user_id, repo_key):
    full = repo_key.split(":", 1)[1] if ":" in repo_key else repo_key
    owner, _, name = full.partition("/")
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM user_repos WHERE user_id=? AND repo_key=?",
                  (str(user_id), repo_key))
        c.execute("INSERT INTO user_repos (user_id, repo_key) VALUES (?,?)",
                  (str(user_id), repo_key))
        if not c.execute("SELECT 1 FROM managed_repos WHERE repo_key=?",
                         (repo_key,)).fetchone():
            c.execute(
                "INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name) "
                "VALUES (?,?,?,?)", (repo_key, owner, name, full))
        db.commit()


def _client(user_id):
    user = {"id": user_id, "username": f"u{user_id}", "auth_type": "jwt"}
    app.dependency_overrides[require_no_session_token] = lambda: user
    app.dependency_overrides[require_org_member] = lambda: user
    return TestClient(app)


class TestInstallApi:
    def test_scope_missing_defaults_to_legacy_org(self):
        client = _client("p1")
        r = client.post("/api/plugins/install", json=_manifest("api-noscope"))
        assert r.status_code == 200, r.text
        assert r.json()["plugin"]["scope"] == "org"
        got = _client("p2").get("/api/plugins/installed")
        assert PREFIX + "api-noscope" in [p["name"] for p in got.json()["plugins"]]

    def test_scope_invalid_400(self):
        client = _client("p1")
        r = client.post("/api/plugins/install", json={**_manifest("api-bad"), "scope": "org"})
        assert r.status_code == 400, r.text

    def test_repo_missing_400(self):
        client = _client("p1")
        r = client.post("/api/plugins/install", json={**_manifest("api-norepo"), "scope": "repo"})
        assert r.status_code == 400, r.text

    def test_non_member_403(self):
        client = _client("p2")
        r = client.post("/api/plugins/install", json={
            **_manifest("api-forbidden"), "scope": "repo", "repo": REPO_A})
        assert r.status_code == 403, r.text

    def test_repo_install_visible_to_same_repo_and_installed_api(self):
        _seed_member("p3", REPO_A)
        client = _client("p3")
        r = client.post("/api/plugins/install", json={
            **_manifest("api-repo"), "scope": "repo", "repo": REPO_A})
        assert r.status_code == 200, r.text
        got = client.get("/api/plugins/installed", params={"repo": REPO_A})
        assert got.status_code == 200, got.text
        row = next(p for p in got.json()["plugins"] if p["name"] == PREFIX + "api-repo")
        assert row["scope"] == "repo" and row["owner_id"] == REPO_A
        client4 = _client("p4")
        _seed_member("p4", REPO_A)
        got4 = client4.get("/api/plugins/installed", params={"repo": REPO_A})
        assert PREFIX + "api-repo" in [p["name"] for p in got4.json()["plugins"]]
        got_b = client4.get("/api/plugins/installed", params={"repo": REPO_B})
        assert got_b.status_code == 403, got_b.text

    def test_user_install_only_self_visible(self):
        _seed_member("p5", REPO_A)
        client = _client("p5")
        r = client.post("/api/plugins/install", json={
            **_manifest("api-user"), "scope": "user"})
        assert r.status_code == 200, r.text
        got = client.get("/api/plugins/installed", params={"repo": REPO_A})
        assert PREFIX + "api-user" in [p["name"] for p in got.json()["plugins"]]
        client6 = _client("p6")
        _seed_member("p6", REPO_A)
        got6 = client6.get("/api/plugins/installed", params={"repo": REPO_A})
        assert PREFIX + "api-user" not in [p["name"] for p in got6.json()["plugins"]]

    def test_repo_tier_credentials_save_get_roundtrip(self):
        from src.domains.mgmt.user.db import get_credential, set_credential
        from src.kernel.session_manager import db as _db
        _seed_member("p7", REPO_A)
        client = _client("p7")
        r = client.post("/api/plugins/install", json={
            **_manifest("cred-repo"), "scope": "repo", "repo": REPO_A,
            "credentials": [{"key": "MY_TOKEN", "required": True}]})
        assert r.status_code == 200, r.text
        r = client.post(f"/api/plugins/{PREFIX}cred-repo/credentials",
                        json={"config": {"MY_TOKEN": "secret-1", "FREE_KEY": "nope"}},
                        params={"repo": REPO_A})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body.get("configured_keys") == ["MY_TOKEN"], body
        g = client.get(f"/api/plugins/{PREFIX}cred-repo/credentials",
                       params={"repo": REPO_A})
        assert g.status_code == 200, g.text
        gj = g.json()
        assert gj.get("configured_keys") == ["MY_TOKEN"], gj
        assert gj.get("complete") is True, gj
        with db_lock:
            row = _db.execute(
                "SELECT config_json FROM user_credentials WHERE user_id=? AND provider=?",
                ("p7", f"plugin:{PREFIX}cred-repo")).fetchone()
        assert row is not None, "凭据应写入 user_credentials（repo 档上下文贯通）"

    def test_repo_tier_credentials_save_without_context_404(self):
        from src.kernel.session_manager import db as _db
        _seed_member("p8", REPO_A)
        client = _client("p8")
        r = client.post("/api/plugins/install", json={
            **_manifest("cred-ctx"), "scope": "repo", "repo": REPO_A,
            "credentials": [{"key": "MY_TOKEN", "required": True}]})
        assert r.status_code == 200, r.text
        r = client.post(f"/api/plugins/{PREFIX}cred-ctx/credentials",
                        json={"config": {"MY_TOKEN": "secret-1"}})
        assert r.status_code == 404, r.text
        with db_lock:
            row = _db.execute(
                "SELECT 1 FROM user_credentials WHERE user_id=? AND provider=?",
                ("p8", f"plugin:{PREFIX}cred-ctx")).fetchone()
        assert row is None, "无上下文拒绝路径不得写凭据"


class TestMigrationIdempotent:
    def test_rebuild_from_legacy_unique_name_schema(self, tmp_path):
        import sqlite3
        from src.domains.mgmt.migrations.plugin_registry_scope import (
            add_plugin_registry_scope, _unique_key_columns, BAK_TABLE)

        conn = sqlite3.connect(str(tmp_path / "legacy.db"))
        conn.execute(
            "CREATE TABLE grape_t_plugin_registry ("
            "id TEXT PRIMARY KEY, name TEXT NOT NULL, "
            "version TEXT DEFAULT '1.0.0', display_name TEXT DEFAULT '', "
            "description TEXT DEFAULT '', author TEXT DEFAULT '', "
            "credentials_json TEXT DEFAULT '[]', bundled_skills_json TEXT DEFAULT '[]', "
            "status TEXT DEFAULT 'installed', source TEXT DEFAULT 'market', "
            "created_at TEXT DEFAULT (datetime('now')), updated_at TEXT DEFAULT (datetime('now')), "
            "UNIQUE(name))")
        legacy = [
            ("id-1", PREFIX + "legacy-a", "1.0.0", "legacy A"),
            ("id-2", PREFIX + "legacy-b", "2.0.0", "legacy B"),
        ]
        conn.executemany(
            "INSERT INTO grape_t_plugin_registry (id, name, version, display_name) "
            "VALUES (?,?,?,?)", legacy)
        conn.commit()

        add_plugin_registry_scope(conn=conn)

        cols = {r[1] for r in conn.execute(
            "PRAGMA table_info(grape_t_plugin_registry)").fetchall()}
        assert {"scope", "owner_id"} <= cols
        assert ("name", "scope", "owner_id") in _unique_key_columns(conn.cursor())
        rows = conn.execute(
            "SELECT id, name, version, scope, owner_id FROM grape_t_plugin_registry "
            "ORDER BY id").fetchall()
        assert [(r[0], r[1], r[2]) for r in rows] == [
            (r[0], r[1], r[2]) for r in legacy]
        assert all(r[3] == "org" and r[4] == "" for r in rows)
        assert conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name=?", (BAK_TABLE,)).fetchone() is None
        conn.execute(
            "INSERT INTO grape_t_plugin_registry (id, name, scope, owner_id) "
            "VALUES (?,?,?,?)", ("id-3", PREFIX + "legacy-a", "repo", REPO_A))
        conn.commit()
        conn.close()

    def test_repeat_migration_keeps_schema_and_rows(self):
        from src.domains.mgmt.migrations.plugin_registry_scope import (
            add_plugin_registry_scope, _unique_key_columns)
        _install("mig-row", scope="org")
        with db_lock:
            before = db.cursor().execute(
                "SELECT COUNT(*) FROM grape_t_plugin_registry WHERE name LIKE ?",
                (PREFIX + "%",)).fetchone()[0]
        add_plugin_registry_scope()
        add_plugin_registry_scope()
        with db_lock:
            c = db.cursor()
            after = c.execute(
                "SELECT COUNT(*) FROM grape_t_plugin_registry WHERE name LIKE ?",
                (PREFIX + "%",)).fetchone()[0]
            assert ("name", "scope", "owner_id") in _unique_key_columns(c)
            assert c.execute(
                "SELECT scope, owner_id FROM grape_t_plugin_registry WHERE name=?",
                (PREFIX + "mig-row",)).fetchone() == ("org", "")
        assert before == after



class TestVisibilityFiltersFailClosed:

    def test_read_filters_return_none_on_db_error(self, monkeypatch):
        from src.domains.runtime.engine import plugin_state

        def _boom(*a, **k):
            raise RuntimeError("db down")

        monkeypatch.setattr(plugin_state, "_visibility_sql", _boom)
        assert plugin_state._read_disabled_plugin_names(REPO_A, "u1") is None
        assert plugin_state._hidden_plugin_names(REPO_A, "u1") is None

    def test_installed_skips_unfiltered_sources_when_filters_down(self, monkeypatch):
        from src.domains.runtime.engine import plugin_state

        with db_lock:
            c = db.cursor()
            c.execute("CREATE TABLE IF NOT EXISTS installed_plugins ("
                      "id INTEGER PRIMARY KEY AUTOINCREMENT, repo_key TEXT DEFAULT '', "
                      "runtime_id INTEGER DEFAULT 0, name TEXT NOT NULL, version TEXT DEFAULT '', "
                      "display_name TEXT DEFAULT '', description TEXT DEFAULT '')")
            c.execute("DELETE FROM installed_plugins WHERE name=?", (PREFIX + "b5-row",))
            c.execute("INSERT INTO installed_plugins (repo_key, name) VALUES (?, ?)",
                      (REPO_A, PREFIX + "b5-row"))
            db.commit()
        try:
            base = plugin_state.get_installed_plugins(REPO_A, 0, "u1")
            assert PREFIX + "b5-row" in [p["name"] for p in base]

            def _boom(*a, **k):
                raise RuntimeError("db down")
            monkeypatch.setattr(plugin_state, "_visibility_sql", _boom)
            out = plugin_state.get_installed_plugins(REPO_A, 0, "u1")
            names = [p["name"] for p in out]
            assert PREFIX + "b5-row" not in names, names
        finally:
            with db_lock:
                db.cursor().execute("DELETE FROM installed_plugins WHERE name=?",
                                    (PREFIX + "b5-row",))
                db.commit()
