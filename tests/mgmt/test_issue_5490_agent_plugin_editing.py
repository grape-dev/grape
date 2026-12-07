"""Issue #5490 — 引擎详情插件面板可编辑：期望写入 / 启停 / 缺件排队。

Seam（公开接口，用户可见行为）：
1. `PUT /api/settings/agent-runtimes/{rid}/desired-plugins`：整体覆盖写
   `agent_runtimes.desired_plugins`；名称白名单校验；幂等；不可见 404。
2. `set_plugin_status(name, installed|disabled)` + `PUT /api/plugins/{name}/status`：
   installed↔disabled 状态机，不删行不卸载；非法状态/不存在 → 失败。
3. `plugin_state.get_installed_plugins` / `collect_plugin_capabilities`：disabled
   插件不出现在能力注入链（含 scene 节点声明），启用后恢复。
4. DDL：`agent_runtimes.desired_plugins` 纳入表结构；`grape_t_plugin_install_requests`
   队列表幂等建表；缺件请求可落队并读出排队态。
5. 前端 RuntimesView + i18n：期望 pills 增删、启停开关、缺件请求安装/排队态。
"""
import hashlib
import json
import os
import secrets

import pytest
from fastapi.testclient import TestClient

from src.api.deps import (require_no_session_token, require_org_member,
                          require_org_member_or_platform_admin)
from src.api.main import app
from src.kernel.session_manager import db, db_lock

PREFIX = "plug5490-"


# ── fixtures ────────────────────────────────────────────────────────────────

def _mk_runtime(name, cid=0, scope="global", owner_id="", tags=None):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_runtimes "
            "(name, display_name, credential_id, status, healthy, installed, scope, owner_id, "
            "agent_tags) "
            "VALUES (?,?,?,'online',1,1,?,?,?)",
            (PREFIX + name, PREFIX + name, cid, scope, owner_id,
             json.dumps(tags or [])))
        rid = c.lastrowid
        db.commit()
        return rid


def _clean():
    from src.domains.runtime.engine import plugin_state
    plugin_state.invalidate_plugin_cache()
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_runtimes WHERE name LIKE ?", (PREFIX + "%",))
        c.execute("DELETE FROM grape_t_plugin_skill WHERE plugin_id IN "
                  "(SELECT id FROM grape_t_plugin_registry WHERE name LIKE ?)", (PREFIX + "%",))
        c.execute("DELETE FROM grape_t_plugin_registry WHERE name LIKE ?", (PREFIX + "%",))
        try:
            c.execute("DELETE FROM grape_t_plugin_install_requests WHERE plugin_name LIKE ?", (PREFIX + "%",))
        except Exception:
            pass
        db.commit()


@pytest.fixture(autouse=True)
def _isolation():
    _clean()
    yield
    _clean()
    for dep in (require_org_member_or_platform_admin, require_no_session_token, require_org_member):
        app.dependency_overrides.pop(dep, None)


def _client(overrides=None):
    for dep, fn in (overrides or {}).items():
        app.dependency_overrides[dep] = fn
    return TestClient(app)


def _install(name):
    from src.domains.mgmt.plugins import registry
    out = registry.install_plugin({
        "name": name, "version": "1.0.0", "display_name": name,
        "description": f"{name} capability",
    })
    assert out["ok"], out
    return out


# ── 1. desired-plugins 写入 ─────────────────────────────────────────────────

class TestDesiredPluginsWrite:
    @pytest.fixture
    def user(self):
        return {"id": 5490, "username": "plug5490-user", "auth_type": "jwt"}

    def _client(self, user):
        return _client({require_org_member_or_platform_admin: lambda: user})

    def test_write_and_overwrite_are_idempotent(self, user):
        rid = _mk_runtime("desired-basic")
        client = self._client(user)
        r = client.put(f"/api/settings/agent-runtimes/{rid}/desired-plugins",
                       json={"plugins": ["alpha", "beta", "alpha"]})
        assert r.status_code == 200, r.text
        assert r.json()["desired_plugins"] == ["alpha", "beta"]

        with db_lock:
            row = db.cursor().execute(
                "SELECT desired_plugins FROM agent_runtimes WHERE id=?", (rid,)).fetchone()
        assert json.loads(row[0]) == ["alpha", "beta"]

        # 同值重写幂等
        r2 = client.put(f"/api/settings/agent-runtimes/{rid}/desired-plugins",
                        json={"plugins": ["alpha", "beta"]})
        assert r2.status_code == 200, r2.text
        with db_lock:
            row2 = db.cursor().execute(
                "SELECT desired_plugins FROM agent_runtimes WHERE id=?", (rid,)).fetchone()
        assert json.loads(row2[0]) == ["alpha", "beta"]

        # 整体覆盖：移除 alpha
        r3 = client.put(f"/api/settings/agent-runtimes/{rid}/desired-plugins",
                        json={"plugins": ["beta"]})
        assert r3.status_code == 200, r3.text
        detail = client.get(f"/api/settings/agent-runtimes/{rid}")
        assert "beta" in detail.json()["desired_plugins"]
        assert "alpha" not in detail.json()["desired_plugins"]

    def test_rejects_invalid_name_and_invisible_runtime(self, user):
        rid = _mk_runtime("desired-invalid")
        client = self._client(user)
        r = client.put(f"/api/settings/agent-runtimes/{rid}/desired-plugins",
                       json={"plugins": ["ok-name", "Bad Name!"]})
        assert r.status_code == 400, r.text
        assert client.put("/api/settings/agent-runtimes/999999999/desired-plugins",
                          json={"plugins": ["ok-name"]}).status_code == 404

    def test_seed_and_console_desired_sources_are_separated(self, user, monkeypatch):
        """Spec-1：详情分源下发种子/控制台；PUT 只覆盖控制台列，种子不随移除复活。"""
        from src.domains.mgmt.plugins import resolver
        monkeypatch.setattr(
            resolver, "desired_plugins_for_tags",
            lambda tags: ["seed-only"] if "coding" in (tags or []) else [])
        rid = _mk_runtime("desired-seed", tags=["coding"])
        client = self._client(user)
        r = client.put(f"/api/settings/agent-runtimes/{rid}/desired-plugins",
                       json={"plugins": ["console-a"]})
        assert r.status_code == 200, r.text
        assert r.json()["desired_plugins"] == ["console-a"]

        detail = client.get(f"/api/settings/agent-runtimes/{rid}").json()
        assert detail["desired_plugins_seed"] == ["seed-only"]
        assert detail["desired_plugins_console"] == ["console-a"]
        assert detail["desired_plugins"] == ["console-a", "seed-only"]

        # 前端不会把种子回写；即使控制台清空，种子仍在（后端 seed∪console 语义）
        assert client.put(f"/api/settings/agent-runtimes/{rid}/desired-plugins",
                          json={"plugins": []}).status_code == 200
        detail2 = client.get(f"/api/settings/agent-runtimes/{rid}").json()
        assert detail2["desired_plugins_seed"] == ["seed-only"]
        assert detail2["desired_plugins_console"] == []
        assert detail2["desired_plugins"] == ["seed-only"]

    def test_full_chain_desired_then_disable_enable(self, monkeypatch):
        """AC-1 可复现全链：设期望 → 停用（能力链剔除）→ 启用（恢复）→ 移除期望。

        浏览器手工验收的核心写入/注入链在本用例以同一公开端点复跑，作为
        `evidence/p03/manual_acceptance.md` 的机器证据。
        """
        from src.domains.mgmt.plugins import registry
        from src.domains.runtime.engine import plugin_state
        name = PREFIX + "fullchain"
        _install(name)
        rid = _mk_runtime("fullchain")
        client = self._client(user={"id": 5490, "username": "plug5490-user",
                                    "auth_type": "jwt"})
        base = "/api/settings/agent-runtimes/" + str(rid)

        r = client.put(base + "/desired-plugins", json={"plugins": [name]})
        assert r.status_code == 200, r.text
        assert name in client.get(base).json()["desired_plugins"]

        registry.set_plugin_status(name, "disabled")
        plugin_state.invalidate_plugin_cache()
        installed = [p["name"] for p in plugin_state.get_installed_plugins("gitcode:o/r")]
        assert name not in installed

        registry.set_plugin_status(name, "installed")
        plugin_state.invalidate_plugin_cache()
        installed = [p["name"] for p in plugin_state.get_installed_plugins("gitcode:o/r")]
        assert name in installed

        assert client.put(base + "/desired-plugins",
                          json={"plugins": []}).status_code == 200
        assert name not in client.get(base).json()["desired_plugins"]


# ── 2. registry 启停状态机 ─────────────────────────────────────────────────

class TestRegistryStatus:
    def test_disable_is_reversible_and_keeps_row(self):
        from src.domains.mgmt.plugins import registry
        _install(PREFIX + "toggle")
        out = registry.set_plugin_status(PREFIX + "toggle", "disabled")
        assert out["ok"] is True, out
        assert registry.get_plugin(PREFIX + "toggle")["status"] == "disabled"
        # 行未被删除（不卸载）
        with db_lock:
            row = db.cursor().execute(
                "SELECT COUNT(*) FROM grape_t_plugin_registry WHERE name=?",
                (PREFIX + "toggle",)).fetchone()
        assert row[0] == 1
        # 重复停用幂等
        assert registry.set_plugin_status(PREFIX + "toggle", "disabled")["ok"] is True
        # 启用恢复
        assert registry.set_plugin_status(PREFIX + "toggle", "installed")["ok"] is True
        assert registry.get_plugin(PREFIX + "toggle")["status"] == "installed"

    def test_invalid_status_and_unknown_plugin_fail(self):
        from src.domains.mgmt.plugins import registry
        _install(PREFIX + "badstatus")
        assert registry.set_plugin_status(PREFIX + "badstatus", "bogus")["ok"] is False
        assert registry.set_plugin_status(PREFIX + "missing", "disabled")["ok"] is False

    def test_status_endpoint(self):
        _install(PREFIX + "api-toggle")
        from src.domains.mgmt.routes import plugins as plugin_routes
        user = {"id": 5490, "username": "plug5490-user", "auth_type": "jwt"}
        client = _client({require_no_session_token: lambda: user})
        r = client.put(f"/api/plugins/{PREFIX}api-toggle/status", json={"status": "disabled"})
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "disabled"
        r2 = client.put(f"/api/plugins/{PREFIX}api-toggle/status", json={"status": "installed"})
        assert r2.status_code == 200, r2.text
        assert r2.json()["status"] == "installed"


# ── 3. disabled 不出现在能力注入链 ─────────────────────────────────────────

class TestDisabledFilter:
    @pytest.fixture(autouse=True)
    def _no_materialized(self):
        # 只用「暂时无 B5 物化表」形态；临时改名而非 DROP，用例结束恢复原表与数据，
        # 避免跨模块污染（S1 测试卫生）。
        from src.domains.runtime.engine import plugin_state
        plugin_state.invalidate_plugin_cache()
        _bak = "installed_plugins__5490_bak"
        with db_lock:
            c = db.cursor()
            has_bak = c.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                (_bak,)).fetchone()
            if has_bak:  # 上一轮异常残留，先还原
                c.execute("DROP TABLE IF EXISTS installed_plugins")
                c.execute(f"ALTER TABLE {_bak} RENAME TO installed_plugins")
            has_tbl = c.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='installed_plugins'"
            ).fetchone()
            if has_tbl:
                c.execute(f"ALTER TABLE installed_plugins RENAME TO {_bak}")
            db.commit()
        yield
        with db_lock:
            c = db.cursor()
            bak = c.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                (_bak,)).fetchone()
            if bak:
                c.execute("DROP TABLE IF EXISTS installed_plugins")
                c.execute(f"ALTER TABLE {_bak} RENAME TO installed_plugins")
            db.commit()
        plugin_state.invalidate_plugin_cache()

    def test_disabled_plugin_filtered_and_reenable_restores(self):
        from src.domains.mgmt.plugins import registry
        from src.domains.runtime.engine import plugin_state
        _install(PREFIX + "filter")
        names = [p["name"] for p in plugin_state.get_installed_plugins("gitcode:o/r")]
        assert PREFIX + "filter" in names

        registry.set_plugin_status(PREFIX + "filter", "disabled")
        plugin_state.invalidate_plugin_cache()
        names = [p["name"] for p in plugin_state.get_installed_plugins("gitcode:o/r")]
        assert PREFIX + "filter" not in names

        registry.set_plugin_status(PREFIX + "filter", "installed")
        plugin_state.invalidate_plugin_cache()
        names = [p["name"] for p in plugin_state.get_installed_plugins("gitcode:o/r")]
        assert PREFIX + "filter" in names

    def test_disabled_declared_plugin_not_in_collected_capabilities(self, monkeypatch):
        from src.domains.mgmt.plugins import registry
        from src.domains.runtime.engine import plugin_state

        _install(PREFIX + "declared")
        registry.set_plugin_status(PREFIX + "declared", "disabled")
        monkeypatch.setattr(
            plugin_state, "get_declared_plugins",
            lambda *a, **k: [{"name": PREFIX + "declared", "version": "", "capabilities": "",
                              "hooks": ["scene_node"], "status": "declared",
                              "health": "unknown", "fingerprint": "", "source": "node_plugins"}])
        plugin_state.invalidate_plugin_cache()
        merged = plugin_state.collect_plugin_capabilities("gitcode:o/r", scene_id="s5490")
        assert PREFIX + "declared" not in [p["name"] for p in merged]

    def test_cache_hit_filters_latest_disabled_without_invalidation(self):
        """Spec S2：跨进程 TTL 窗口内停用也必须在下一次下发即生效。

        模拟另一进程（worker）已缓存能力清单、本进程不调 invalidate_plugin_cache：
        直接改注册表 status=disabled 后，缓存命中路径仍应剔除该插件。
        """
        from src.domains.runtime.engine import plugin_state
        _install(PREFIX + "cacheoff")
        merged = plugin_state.collect_plugin_capabilities("gitcode:o/r")
        assert PREFIX + "cacheoff" in [p["name"] for p in merged]

        # 绕过 registry.set_plugin_status（它会清本进程缓存），模拟其它进程写库
        with db_lock:
            c = db.cursor()
            c.execute(
                "UPDATE grape_t_plugin_registry SET status='disabled' WHERE name=?",
                (PREFIX + "cacheoff",))
            db.commit()

        merged2 = plugin_state.collect_plugin_capabilities("gitcode:o/r")
        assert PREFIX + "cacheoff" not in [p["name"] for p in merged2]


# ── 4. DDL 与队列表 ───────────────────────────────────────────────────────

class TestSchemaAndQueue:
    def test_agent_runtimes_ddl_declares_desired_plugins(self):
        from src.domains.runtime.schema_ddl import _AGENT_RUNTIMES_DDL
        assert "desired_plugins" in _AGENT_RUNTIMES_DDL

    def test_queue_ddl_and_migration_registered(self):
        from src.domains.runtime import schema_ddl
        from src.api import db_setup
        ddl = schema_ddl._GRAPE_T_PLUGIN_INSTALL_REQUESTS_DDL
        assert "grape_t_plugin_install_requests" in ddl
        # A6/A12：表名冠 grape_t_ 前缀；主键 TEXT 非自增
        assert "AUTOINCREMENT" not in ddl, ddl
        for col in ("plugin_name", "version", "source", "runtime_id", "repo_key",
                    "agent_type", "status", "created_at"):
            assert col in ddl, col
        versions = {m.version for m in db_setup._MIGRATIONS}
        assert "202612040001" in versions, "队列表迁移未登记"

    def test_migration_post_check_requires_queue_columns(self, monkeypatch):
        """Spec-2：存量库若有残缺同表，post_check 必须拦下（不能放行盖章）。"""
        from src.domains.runtime import schema_ddl
        from src.domains.runtime.migrations import (
            plugin_desired_plugins_and_install_queue as mig)
        from src.kernel import ddl_safety
        with db_lock:
            c = db.cursor()
            c.execute(schema_ddl._GRAPE_T_PLUGIN_INSTALL_REQUESTS_DDL)
            db.commit()
        original = ddl_safety.table_columns

        def _fake(c_, table):
            cols = set(original(c_, table))
            if table == mig._TABLE:
                cols.discard("status")
            return list(cols)

        monkeypatch.setattr(ddl_safety, "table_columns", _fake)
        with pytest.raises(RuntimeError):
            mig._verify_desired_plugins_and_queue()

    def test_migration_repairs_missing_queue_columns(self, monkeypatch):
        """Spec S1：残缺同表必须能自愈补列，不能永久不盖章 + 启动 ERROR 重试。"""
        from src.domains.runtime import schema_ddl
        from src.domains.runtime.migrations import (
            plugin_desired_plugins_and_install_queue as mig)
        from src.kernel.ddl_safety import table_columns

        table = "plug5490_queue_repair"
        legacy_ddl = (f"CREATE TABLE IF NOT EXISTS {table} "
                      "(id INTEGER PRIMARY KEY AUTOINCREMENT, plugin_name TEXT)")
        with db_lock:
            c = db.cursor()
            c.execute(f"DROP TABLE IF EXISTS {table}")
            c.execute(legacy_ddl)
            db.commit()
        monkeypatch.setattr(schema_ddl, "_GRAPE_T_PLUGIN_INSTALL_REQUESTS_DDL", legacy_ddl)
        monkeypatch.setattr(mig, "_TABLE", table)
        try:
            mig._ensure_desired_plugins_and_queue()
            with db_lock:
                cols = set(table_columns(db.cursor(), table))
            assert set(mig._QUEUE_REQUIRED_COLUMNS) <= cols, cols
        finally:
            with db_lock:
                c = db.cursor()
                c.execute(f"DROP TABLE IF EXISTS {table}")
                db.commit()

    def test_enqueue_and_list_install_requests(self):
        from src.domains.runtime.engine import plugin_negotiation
        request = {"type": "plugin_install_request",
                   "items": [{"name": PREFIX + "queued", "version": "latest",
                              "reason": "console"}],
                   "source_task": "console:1", "channel": "confirmation_card"}
        out = plugin_negotiation.submit_install_request(
            request, repo_key="gitcode:o/r", agent_type="coding", runtime_id=1,
            source="console")
        assert out.get("submitted") is True, out
        rows = plugin_negotiation.list_install_requests(
            repo_key="gitcode:o/r", plugin_name=PREFIX + "queued")
        assert [r["plugin_name"] for r in rows] == [PREFIX + "queued"]
        assert rows[0]["status"] == "queued"
        assert rows[0]["source"] == "console"

    def test_enqueue_dedup_scoped_by_runtime_id(self):
        """Spec-3：同仓库不同 runtime 各自排队，不能被全局按名 dedup 吞掉。"""
        from src.domains.runtime.engine import plugin_negotiation
        name = PREFIX + "runtime-dedup"
        request = {"type": "plugin_install_request",
                   "items": [{"name": name, "version": "latest"}],
                   "source_task": "console:1", "channel": "confirmation_card"}

        def submit(rid):
            return plugin_negotiation.submit_install_request(
                request, repo_key="gitcode:o/r", agent_type="coding",
                runtime_id=rid, source="console")

        first = submit(101)
        assert name in first.get("queued", []), first
        second = submit(102)
        assert name in second.get("queued", []), second
        again = submit(101)
        assert name in again.get("deduped", []), again

        rows = plugin_negotiation.list_install_requests(
            repo_key="gitcode:o/r", plugin_name=name)
        assert sorted(r["runtime_id"] for r in rows) == [101, 102], rows

    def test_console_queue_endpoints(self):
        user = {"id": 5490, "username": "plug5490-user", "auth_type": "jwt",
                "org_id": "", "org_role": "member"}
        # A9（PR #2871）：队列读写现在要求仓库成员身份 —— 先托管 o/r 并加 5490 为成员
        _seed_member_repo("gitcode:o/r", user["id"])
        client = _client({require_org_member: lambda: user})
        r = client.post("/api/plugins/install-requests", json={
            "plugins": [PREFIX + "api-queued"], "repo_key": "gitcode:o/r",
            "agent_type": "coding", "runtime_id": 1})
        assert r.status_code == 200, r.text
        assert PREFIX + "api-queued" in r.json().get("queued", [])
        listed = client.get("/api/plugins/install-requests",
                            params={"repo_key": "gitcode:o/r",
                                    "plugin_name": PREFIX + "api-queued"})
        assert listed.status_code == 200, listed.text
        names = [row["plugin_name"] for row in listed.json()["requests"]]
        assert PREFIX + "api-queued" in names


# ── 5. 前端 + i18n ────────────────────────────────────────────────────────

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
_FE = os.path.normpath(os.path.join(_THIS_DIR, "..", "..", "src", "api", "frontend"))


def _vue():
    with open(os.path.join(_FE, "app", "src", "views", "RuntimesView.vue"), encoding="utf-8") as f:
        return f.read()


def _fn_body(src, name):
    i = src.index("function " + name + "(")
    start = src.index("{", i)
    depth = 0
    for j in range(start, len(src)):
        if src[j] == "{":
            depth += 1
        elif src[j] == "}":
            depth -= 1
            if depth == 0:
                return src[start + 1:j]
    raise AssertionError(name + " 括号不闭合")


class TestFrontendEditing:
    def test_template_has_edit_toggle_queue_affordances(self):
        vue = _vue()
        tpl = vue[:vue.index("<script")]
        for marker in ("rtv-plugin-add", "rtv-plugin-remove", "rtv-plugin-toggle",
                       "rtv-plugin-queue", "rtv-plugin-request", "rtv-plugin-picker"):
            assert marker in tpl, marker

    def test_script_calls_public_endpoints(self):
        vue = _vue()
        assert "/settings/agent-runtimes/" in vue and "/desired-plugins" in vue
        assert "/plugins/" in vue and "/status" in vue
        assert "/plugins/install-requests" in vue or "/install-requests" in vue
        assert "rtvPluginRequests" in vue
        # 期望写入必须 PUT 整体覆盖
        body = _fn_body(vue, "saveRtDesiredPlugins")
        assert ".put(" in body and "plugins:" in body

    def test_seed_desired_not_removable_and_only_console_written_back(self):
        """Spec-1：种子 pill 不渲染移除入口，回写/选择器只操作控制台来源。"""
        vue = _vue()
        tpl = vue[:vue.index("<script")]
        assert "isSeedRtDesired(d)" in tpl
        remove_body = _fn_body(vue, "removeRtDesiredPlugin")
        assert "isSeedRtDesired" in remove_body
        assert "rtvPluginDesiredConsole" in remove_body
        picker_body = _fn_body(vue, "openRtPluginPicker")
        assert "rtvPluginDesiredConsole" in picker_body
        load_body = _fn_body(vue, "loadRtPlugins")
        assert "desired_plugins_seed" in load_body and "desired_plugins_console" in load_body

    def test_i18n_keys_present_in_both_packs(self):
        for lang in ("zh", "en"):
            path = os.path.join(_FE, "shell", "locales", lang, "runtimes.json")
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            for key in ("plugin_add", "plugin_remove", "plugin_seed_hint",
                        "plugin_enable", "plugin_disable",
                        "plugin_disabled", "plugin_request_install", "plugin_queued",
                        "plugin_global_badge", "plugin_global_hint",
                        "plugin_global_confirm",
                        "plugin_desired_saved", "plugin_status_saved"):
                assert data["label"].get(key) or data["toast"].get(key), \
                    f"{lang} 缺少 {key}"
            assert data["label"]["plugin_add"], lang
            assert data["toast"]["plugin_status_saved"], lang

# ── 6. A9/CS5-15（PR #2871）：队列读写与插件读端点的仓库成员校验 ────────────

QUEUE_REPO_A = "gitcode:qa-guard/repo-a"
QUEUE_REPO_B = "gitcode:qa-guard/repo-b"


def _seed_member_repo(repo_key: str, user_id) -> None:
    """托管仓库 + user_repos 成员关系（check_repo_access / get_managed_repos 口径）。"""
    full = repo_key.split(":", 1)[1] if ":" in repo_key else repo_key
    owner, _, name = full.partition("/")
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (repo_key,))
        c.execute(
            "INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name) "
            "VALUES (?,?,?,?)", (repo_key, owner, name, full))
        c.execute("DELETE FROM user_repos WHERE user_id=? AND repo_key=?",
                  (str(user_id), repo_key))
        c.execute("INSERT INTO user_repos (user_id, repo_key) VALUES (?,?)",
                  (str(user_id), repo_key))
        db.commit()


def _seed_queue_row(plugin_name: str, repo_key: str) -> None:
    from src.domains.runtime.schema_ddl import _GRAPE_T_PLUGIN_INSTALL_REQUESTS_DDL
    from src.kernel.id_gen import uuid7_str
    with db_lock:
        c = db.cursor()
        c.execute(_GRAPE_T_PLUGIN_INSTALL_REQUESTS_DDL)
        c.execute(
            "INSERT INTO grape_t_plugin_install_requests "
            "(id, plugin_name, version, source, runtime_id, repo_key, agent_type, status) "
            "VALUES (?,?,?,?,?,?,?,'queued')",
            (uuid7_str(), plugin_name, "", "console", 0, repo_key, "coding"))
        db.commit()


def _install_repo_plugin(name: str, repo_key: str) -> None:
    from src.domains.mgmt.plugins import registry
    out = registry.install_plugin({
        "name": name, "version": "1.0.0", "display_name": name,
        "description": f"{name} cap"}, scope="repo", owner_id=repo_key)
    assert out["ok"], out


class TestQueueAndReadAccessGuard:
    """A9（架构守护 BLOCKED）/ CS5-15（双轨 Critical）：跨仓读写必须有成员校验。"""

    MEMBER = {"id": 9001, "username": "qa-guard-member", "auth_type": "jwt"}
    OUTSIDER = {"id": 9002, "username": "qa-guard-outsider", "auth_type": "jwt"}

    def setup_method(self):
        _seed_member_repo(QUEUE_REPO_A, self.MEMBER["id"])
        _seed_queue_row(PREFIX + "queue-aa", QUEUE_REPO_A)
        _seed_queue_row(PREFIX + "queue-bb", QUEUE_REPO_B)

    def teardown_method(self):
        with db_lock:
            c = db.cursor()
            for rk in (QUEUE_REPO_A, QUEUE_REPO_B):
                c.execute("DELETE FROM managed_repos WHERE repo_key=?", (rk,))
                c.execute("DELETE FROM user_repos WHERE repo_key=?", (rk,))
            db.commit()

    def _client(self, user):
        return _client({require_org_member: lambda: user})

    # —— 队列读（GET /install-requests）——

    def test_queue_get_non_member_403(self):
        r = self._client(self.OUTSIDER).get(
            "/api/plugins/install-requests", params={"repo_key": QUEUE_REPO_A})
        assert r.status_code == 403, r.text

    def test_queue_get_member_200(self):
        r = self._client(self.MEMBER).get(
            "/api/plugins/install-requests", params={"repo_key": QUEUE_REPO_A})
        assert r.status_code == 200, r.text
        names = [q["plugin_name"] for q in r.json()["requests"]]
        assert PREFIX + "queue-aa" in names

    def test_queue_get_empty_filter_restricted_to_visible_repos(self):
        """空过滤不再全表可读：只见可见仓库行；无可见仓库 → 空。"""
        r = self._client(self.MEMBER).get("/api/plugins/install-requests")
        assert r.status_code == 200, r.text
        names = [q["plugin_name"] for q in r.json()["requests"]]
        assert PREFIX + "queue-aa" in names
        assert PREFIX + "queue-bb" not in names
        r2 = self._client(self.OUTSIDER).get("/api/plugins/install-requests")
        assert r2.status_code == 200 and r2.json()["requests"] == []

    # —— 队列写（POST /install-requests）——

    def test_queue_post_non_member_403(self):
        r = self._client(self.OUTSIDER).post(
            "/api/plugins/install-requests",
            json={"plugins": [PREFIX + "queue-new"], "repo_key": QUEUE_REPO_A})
        assert r.status_code == 403, r.text

    def test_queue_post_member_200(self):
        r = self._client(self.MEMBER).post(
            "/api/plugins/install-requests",
            json={"plugins": [PREFIX + "queue-new"], "repo_key": QUEUE_REPO_A,
                  "runtime_id": 1})
        assert r.status_code == 200, r.text
        assert r.json()["queued"] == [PREFIX + "queue-new"]

    # —— 插件读端点（详情/列表，共用 _plugin_context 出口）——

    def test_plugin_detail_read_non_member_403(self):
        _install_repo_plugin(PREFIX + "read-guard", QUEUE_REPO_A)
        outsider = self._client(self.OUTSIDER)
        r = outsider.get(f"/api/plugins/{PREFIX}read-guard",
                         params={"repo": QUEUE_REPO_A})
        assert r.status_code == 403, r.text
        member = self._client(self.MEMBER)
        r2 = member.get(f"/api/plugins/{PREFIX}read-guard",
                        params={"repo": QUEUE_REPO_A})
        assert r2.status_code == 200, r2.text
        assert r2.json()["name"] == PREFIX + "read-guard"

    def test_installed_list_read_non_member_403(self):
        outsider = self._client(self.OUTSIDER)
        r = outsider.get("/api/plugins/installed", params={"repo": QUEUE_REPO_A})
        assert r.status_code == 403, r.text


# ── 7. B2（PR #2871 Critical-1）：期望插件清单长度上限边界断言 ────────────────

def test_desired_plugins_boundary_max():
    """默认 100：100 个合法名通过；第 101 个 400 拦截（与 env_int 默认值同源）。"""
    from fastapi import HTTPException
    from src.domains.mgmt.routes.settings import (
        _DESIRED_PLUGIN_MAX, _normalize_desired_plugin_names)

    assert _DESIRED_PLUGIN_MAX == 100
    ok = [f"plug-{i}" for i in range(_DESIRED_PLUGIN_MAX)]
    assert len(_normalize_desired_plugin_names(ok)) == _DESIRED_PLUGIN_MAX
    with pytest.raises(HTTPException) as exc:
        _normalize_desired_plugin_names(ok + ["plug-overflow"])
    assert exc.value.status_code == 400


# ── 8. A7（PR #2871）：队列保留策略 + 查询索引 ───────────────────────────────

class TestQueueRetentionAndIndexes:
    def test_migration_creates_query_indexes(self):
        """A7：迁移 ensure 在队列表上补 runtime_id / repo_key 查询索引（sqlite 侧）。"""
        from src.domains.runtime.migrations import (
            plugin_desired_plugins_and_install_queue as mig)

        mig._ensure_desired_plugins_and_queue()
        with db_lock:
            rows = db.cursor().execute(
                "SELECT name FROM sqlite_master WHERE type='index' "
                "AND tbl_name='grape_t_plugin_install_requests'").fetchall()
        names = {r[0] for r in rows}
        assert "idx_plugin_install_requests_runtime" in names, names
        assert "idx_plugin_install_requests_repo" in names, names

    def test_enqueue_purges_stale_rows_keeps_fresh(self):
        """A7：入队时清理超保留期行（默认 30 天）；保留期内行不受影响。"""
        from datetime import datetime, timedelta, timezone
        from src.kernel.id_gen import uuid7_str
        from src.domains.runtime.engine import plugin_negotiation

        stale = (datetime.now(timezone.utc) - timedelta(days=40)).strftime("%Y-%m-%d %H:%M:%S")
        with db_lock:
            c = db.cursor()
            c.execute(_DDL())
            for name, created in ((PREFIX + "stale-old", stale),
                                  (PREFIX + "fresh-keep", None)):
                c.execute(
                    "INSERT INTO grape_t_plugin_install_requests "
                    "(id, plugin_name, version, source, runtime_id, repo_key, agent_type, "
                    "status, created_at, updated_at) VALUES (?,?,?,?,?,?,?,'queued',?,?)",
                    (uuid7_str(), name, "", "console", 0, "gitcode:o/r", "coding",
                     created or datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
                     created or datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")))
            db.commit()

        out = plugin_negotiation.submit_install_request(
            {"type": "plugin_install_request",
             "items": [{"name": PREFIX + "purge-trigger", "reason": "test"}],
             "source_task": "purge-test", "channel": "unified_queue"},
            repo_key="gitcode:o/r", agent_type="coding")
        assert out.get("submitted") and out.get("channel") == "unified_queue", out

        with db_lock:
            names = {r[0] for r in db.cursor().execute(
                "SELECT plugin_name FROM grape_t_plugin_install_requests "
                "WHERE plugin_name LIKE ?", (PREFIX + "%",)).fetchall()}
        assert PREFIX + "stale-old" not in names, "超保留期（40 天）的行应被清理"
        assert PREFIX + "fresh-keep" in names, "保留期内的行不得被误删"
        assert PREFIX + "purge-trigger" in names


def _DDL() -> str:
    from src.domains.runtime.schema_ddl import _GRAPE_T_PLUGIN_INSTALL_REQUESTS_DDL
    return _GRAPE_T_PLUGIN_INSTALL_REQUESTS_DDL
