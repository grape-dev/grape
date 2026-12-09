"""Issue #5509 — 插件安装归属三档（org/repo/user）+「我的插件」管理接线。

测试 seam（公开接口/用户可见行为）：
- `registry.install_plugin(manifest, scope, owner_id)` / `uninstall_plugin(name, scope, owner_id)`
- `registry.list_plugins(repo_key, user_id)` / `get_plugin(name, repo_key, user_id)`
- `plugin_state.get_installed_plugins(repo_key, user_id=...)`（能力注入过滤 + 缓存 context）
- `POST /api/plugins/install`（scope 校验 400 / repo 缺参 400 / 非成员 403）
- `GET /api/plugins/installed?repo=`（按 context 返回）
- 迁移 `add_plugin_registry_scope` 幂等（重复执行不报错、唯一键三元）
"""
import os

os.environ["DEVOPS_DB_PATH"] = os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from src.api.deps import require_no_session_token, require_org_member  # noqa: E402
from src.api.main import app  # noqa: E402
from src.domains.mgmt.plugins import registry  # noqa: E402
from src.domains.runtime.engine import plugin_state  # noqa: E402
from src.kernel.session_manager import db, db_lock  # noqa: E402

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
        # CS3-08（PR #3129 双轨 Required）：凭据往返用例写 user_credentials，
        # fixture 不清则残留行让重跑「保存后应有行」由旧行满足、404 用例假红——
        # 清 plugin:issue5509-* 行让两条用例幂等。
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
        # 个人档跟随本人而非仓库：同一用户切到另一个仓仍可见
        assert PREFIX + "user-a" in _names(registry.list_plugins(REPO_B, "u1"))
        assert registry.get_plugin(PREFIX + "user-a", "", "u1") is not None
        assert registry.get_plugin(PREFIX + "user-a", "", "u2") is None

    def test_same_name_repo_and_user_coexist_and_uninstall_one(self):
        _install("same-name", scope="repo", owner=REPO_A)
        _install("same-name", scope="user", owner="u1")
        rows = registry.list_plugins(REPO_A, "u1")
        same = [r for r in rows if r["name"] == PREFIX + "same-name"]
        assert len(same) == 2, same
        # 个人档优先命中（同名覆盖）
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
        # 同一 repo/scene 的第二次调用来自不同用户：缓存键带 context，不得串味
        assert PREFIX + "cache-user" not in _names(
            plugin_state.collect_plugin_capabilities(REPO_A, user_id="u2"))

    def test_install_and_uninstall_invalidate_capability_cache(self):
        """a1：安装/卸载必须立即失效能力清单缓存（否则同仓成员被 TTL 挡住）。"""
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
        """c3：市场版本切换后安装注册表 version 同步（我的插件列/注入版本不滞后）。"""
        _install("sync-ver", scope="user", owner="u1")
        assert registry.sync_installed_version(
            PREFIX + "sync-ver", "user", "u1", "2.0.0") == 1
        assert registry.get_plugin(
            PREFIX + "sync-ver", user_id="u1")["version"] == "2.0.0"


def _seed_member(user_id, repo_key):
    """成员种子（A9/CS5-15 后口径）：user_repos + managed_repos 双写——
    check_repo_access 以 get_managed_repos（JOIN user_repos）为判定面，
    只种 user_repos 的旧行为会把「真实成员」误判成 403。"""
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
        """c1：缺省 scope 沿用旧客户端「全局安装」语义（org），不得降为个人档。"""
        client = _client("p1")
        r = client.post("/api/plugins/install", json=_manifest("api-noscope"))
        assert r.status_code == 200, r.text
        assert r.json()["plugin"]["scope"] == "org"
        # org 档全量可见（其他用户不带 repo 也能看到）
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
        # 同仓其他成员可见
        client4 = _client("p4")
        _seed_member("p4", REPO_A)
        got4 = client4.get("/api/plugins/installed", params={"repo": REPO_A})
        assert PREFIX + "api-repo" in [p["name"] for p in got4.json()["plugins"]]
        # 其它仓：非成员读取被拒（A9/CS5-15：repo 过滤要求成员身份，403 强于"不可见"）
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

    # ── PR #3058 测试缺口补齐：凭据保存/回显端点的 repo 上下文（#5509 A1）──
    # 回归形态（PR #2871 P1-3，58553e9a7 修复）：save 端点曾以无上下文
    # get_plugin(name) 查 registry——repo 档安装行不可见 → 404 早于写库，
    # 凭据从未保存且 declared_keys=∅ 静默丢键。本用例锁住 repo 档三链路。
    def test_repo_tier_credentials_save_get_roundtrip(self):
        from src.domains.mgmt.user.db import get_credential, set_credential
        from src.kernel.session_manager import db as _db
        _seed_member("p7", REPO_A)
        client = _client("p7")
        r = client.post("/api/plugins/install", json={
            **_manifest("cred-repo"), "scope": "repo", "repo": REPO_A,
            "credentials": [{"key": "MY_TOKEN", "required": True}]})
        assert r.status_code == 200, r.text
        # save：带 repo 上下文应命中 registry 行（曾为 404「插件不存在」）
        r = client.post(f"/api/plugins/{PREFIX}cred-repo/credentials",
                        json={"config": {"MY_TOKEN": "secret-1", "FREE_KEY": "nope"}},
                        params={"repo": REPO_A})
        assert r.status_code == 200, r.text
        body = r.json()
        # 只收声明键（未声明键被丢弃，防注入）
        assert body.get("configured_keys") == ["MY_TOKEN"], body
        # GET 存在性回显 + complete 判定（required 声明键齐）
        g = client.get(f"/api/plugins/{PREFIX}cred-repo/credentials",
                       params={"repo": REPO_A})
        assert g.status_code == 200, g.text
        gj = g.json()
        assert gj.get("configured_keys") == ["MY_TOKEN"], gj
        assert gj.get("complete") is True, gj
        # 数据面：user_credentials 有 provider=plugin:{name} 行
        with db_lock:
            row = _db.execute(
                "SELECT config_json FROM user_credentials WHERE user_id=? AND provider=?",
                ("p7", f"plugin:{PREFIX}cred-repo")).fetchone()
        assert row is not None, "凭据应写入 user_credentials（repo 档上下文贯通）"

    def test_repo_tier_credentials_save_without_context_404(self):
        # 无 repo 上下文（裸名调用）：repo 档行不可见——save 端点按不存在拒绝，
        # 不得静默落一个无声明面（曾为 200 + configured_keys=[] 假成功）。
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
        """a3：旧表 UNIQUE(name) 真正走重建/搬数/交换（不是早退分支）。"""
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
        # 交换后备份表已清理；同名不同归属可并存（旧 UNIQUE(name) 已解除）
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


# ── CS3-01（PR #3058 第 1 轮 Critical）：可见性过滤读取失败 → fail-closed ────

class TestVisibilityFiltersFailClosed:
    """过滤名单读取异常时：disabled/hidden 返回 None（≠空集），B5/自报来源弃用。"""

    def test_read_filters_return_none_on_db_error(self, monkeypatch):
        """查询异常 → None（与「确认无」空集可区分）。"""
        from src.domains.runtime.engine import plugin_state

        def _boom(*a, **k):
            raise RuntimeError("db down")

        monkeypatch.setattr(plugin_state, "_visibility_sql", _boom)
        assert plugin_state._read_disabled_plugin_names(REPO_A, "u1") is None
        assert plugin_state._hidden_plugin_names(REPO_A, "u1") is None

    def test_installed_skips_unfiltered_sources_when_filters_down(self, monkeypatch):
        """filters 不可用 → B5 物化表不再被采用（即便有行），走注册表兜底。"""
        from src.domains.runtime.engine import plugin_state

        # 造一个会被 B5 来源命中的物化行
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
            assert PREFIX + "b5-row" in [p["name"] for p in base]  # 正常态 B5 命中

            def _boom(*a, **k):
                raise RuntimeError("db down")
            monkeypatch.setattr(plugin_state, "_visibility_sql", _boom)
            out = plugin_state.get_installed_plugins(REPO_A, 0, "u1")
            # 过滤不可用 → B5 弃用，注册表兜底（registry 无此名 → 不出现）
            names = [p["name"] for p in out]
            assert PREFIX + "b5-row" not in names, names
        finally:
            with db_lock:
                db.cursor().execute("DELETE FROM installed_plugins WHERE name=?",
                                    (PREFIX + "b5-row",))
                db.commit()
