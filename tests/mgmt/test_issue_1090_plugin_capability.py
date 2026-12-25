import json
import os
import sys
import time
import uuid

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ["DEVOPS_DB_PATH"] = os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db")

import pytest
from src.kernel.session_manager import db, db_lock

TEST_REPO = "gitcode:test-org1090/test-repo"


@pytest.fixture(autouse=True)
def _bind_plugins_port():
    from src.kernel.ports import plugins as plugins_port
    from src.domains.runtime.engine import plugin_state
    plugins_port.bind(plugin_state, replace=True)
    yield


@pytest.fixture(autouse=True)
def _clean_plugin_state():
    from src.domains.runtime.engine import plugin_state

    def _clear_registry():
        try:
            with db_lock:
                c = db.cursor()
                c.execute("DELETE FROM grape_t_plugin_skill")
                c.execute("DELETE FROM grape_t_plugin_registry")
                db.commit()
        except Exception:
            pass

    plugin_state.invalidate_plugin_cache()
    _clear_registry()
    _clear_request_queue_rows()
    yield
    try:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM installed_plugins WHERE repo_key=?", (TEST_REPO,))
            db.commit()
    except Exception:
        pass
    _clear_registry()
    _clear_request_queue_rows()
    plugin_state.invalidate_plugin_cache()


def _clear_request_queue_rows():
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "DELETE FROM grape_t_plugin_install_requests "
                "WHERE plugin_name LIKE 'plug-1090-%' OR plugin_name LIKE '@huawei/%'")
            db.commit()
    except Exception:
        pass


def _create_installed_plugins_table():
    with db_lock:
        c = db.cursor()
        c.execute(
            "CREATE TABLE IF NOT EXISTS installed_plugins ("
            " id INTEGER PRIMARY KEY AUTOINCREMENT,"
            " repo_key TEXT DEFAULT '',"
            " runtime_id INTEGER DEFAULT 0,"
            " name TEXT NOT NULL,"
            " version TEXT DEFAULT '',"
            " fingerprint TEXT DEFAULT '',"
            " capabilities TEXT DEFAULT '',"
            " hook_types TEXT DEFAULT '',"
            " health TEXT DEFAULT 'unknown',"
            " updated_at TEXT DEFAULT (datetime('now')))"
        )
        db.commit()


def _insert_plugin(name, version="1.0.0", capabilities="CLI 调用示例产品",
                   hook_types="scene_node", health="healthy"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO installed_plugins (repo_key, runtime_id, name, version, fingerprint,"
            " capabilities, hook_types, health) VALUES (?,?,?,?,?,?,?,?)",
            (TEST_REPO, 0, name, version, "fp-" + name, capabilities, hook_types, health)
        )
        db.commit()


class TestPluginStateContract:

    def test_installed_missing_table_degrades_empty(self):
        from src.domains.runtime.engine import plugin_state
        with db_lock:
            c = db.cursor()
            c.execute("DROP TABLE IF EXISTS installed_plugins")
            db.commit()
        plugin_state.invalidate_plugin_cache()
        assert plugin_state.get_installed_plugins(TEST_REPO) == []

    def test_installed_reads_contract_rows(self):
        from src.domains.runtime.engine import plugin_state
        _create_installed_plugins_table()
        _insert_plugin("@huawei/devkit", version="2.1.0",
                       capabilities="devkit CLI", hook_types="scene_node,skill_ref")
        items = plugin_state.get_installed_plugins(TEST_REPO)
        assert len(items) == 1
        item = items[0]
        assert item["name"] == "@huawei/devkit"
        assert item["version"] == "2.1.0"
        assert item["status"] == "installed"
        assert "scene_node" in item["hooks"]

    def test_declared_reads_scene_node_plugins(self, monkeypatch):
        from src.domains.runtime.engine import plugin_state
        monkeypatch.setattr(
            "src.domains.mgmt.pipeline_config.get_pipeline_config",
            lambda scene_id, repo_key="": {
                "nodes": [{"skill": "coding", "plugins": ["@huawei/obs"]}]
            },
            raising=False,
        )
        items = plugin_state.get_declared_plugins("scene-x", repo_key=TEST_REPO)
        assert len(items) == 1
        assert items[0]["name"] == "@huawei/obs"
        assert items[0]["status"] == "declared"
        assert "scene_node" in items[0]["hooks"]

    def test_declared_without_plugins_field_degrades_empty(self, monkeypatch):
        from src.domains.runtime.engine import plugin_state
        monkeypatch.setattr(
            "src.domains.mgmt.pipeline_config.get_pipeline_config",
            lambda scene_id, repo_key="": {"nodes": [{"skill": "coding"}]},
            raising=False,
        )
        assert plugin_state.get_declared_plugins("scene-x", repo_key=TEST_REPO) == []

    def test_collect_merges_installed_and_declared(self, monkeypatch):
        from src.domains.runtime.engine import plugin_state
        _create_installed_plugins_table()
        _insert_plugin("@huawei/devkit")
        monkeypatch.setattr(
            "src.domains.mgmt.pipeline_config.get_pipeline_config",
            lambda scene_id, repo_key="": {
                "nodes": [{"skill": "coding", "plugins": ["@huawei/devkit", "@huawei/obs"]}]
            },
            raising=False,
        )
        items = plugin_state.collect_plugin_capabilities(TEST_REPO, scene_id="scene-x")
        names = [i["name"] for i in items]
        assert names.count("@huawei/devkit") == 1
        assert "@huawei/obs" in names
        by_name = {i["name"]: i for i in items}
        assert by_name["@huawei/devkit"]["status"] == "installed"
        assert by_name["@huawei/obs"]["status"] == "declared"

    def test_read_failure_never_raises(self, monkeypatch):
        from src.domains.runtime.engine import plugin_state

        def _boom(*a, **k):
            raise RuntimeError("db gone")

        monkeypatch.setattr(plugin_state, "get_installed_plugins", _boom)
        monkeypatch.setattr(plugin_state, "get_declared_plugins", _boom)
        assert plugin_state.collect_plugin_capabilities(TEST_REPO) == []


EVT = {
    "type": "issue_opened", "source": "gitcode", "repository": "test-org1090/test-repo",
    "repo_key": TEST_REPO,
    "title": "t", "body": "b", "actor": "a", "issue_id": "#1090", "payload": {},
}


def _patch_collect(monkeypatch, items):
    from src.domains.runtime.engine import plugin_state
    monkeypatch.setattr(plugin_state, "collect_plugin_capabilities",
                        lambda *a, **k: list(items))
    monkeypatch.setattr("src.prompt_builder._build_scene_advanced_options",
                        lambda *a, **k: "")
    monkeypatch.setattr("src.api.session_store.get_issue_scene",
                        lambda *a, **k: ("", None), raising=False)


class TestPromptCapabilitySection:

    def test_prompt_contains_section_with_entries(self, monkeypatch):
        _patch_collect(monkeypatch, [
            {"name": "@huawei/devkit", "version": "2.1.0", "capabilities": "devkit CLI",
             "hooks": ["scene_node", "skill_ref"], "status": "installed",
             "health": "healthy", "fingerprint": "fp-x", "source": "installed_plugins"},
        ])
        from src import prompt_builder
        prompt = prompt_builder.build_devops_agent_prompt(dict(EVT), [], "", ["coding"],
                                                          agent_type="coding")
        assert "## Plugin Capabilities" in prompt
        assert "@huawei/devkit" in prompt
        assert "devkit CLI" in prompt
        assert "scene_node" in prompt

    def test_prompt_empty_list_has_placeholder(self, monkeypatch):
        _patch_collect(monkeypatch, [])
        from src import prompt_builder
        prompt = prompt_builder.build_devops_agent_prompt(dict(EVT), [], "", ["coding"],
                                                          agent_type="coding")
        assert "## Plugin Capabilities" in prompt
        assert "无可用插件" in prompt

    def test_prompt_read_failure_degrades_visible(self, monkeypatch):
        from src.domains.runtime.engine import plugin_state
        from src import prompt_builder

        def _boom(*a, **k):
            raise RuntimeError("db gone")

        monkeypatch.setattr(plugin_state, "collect_plugin_capabilities", _boom)
        monkeypatch.setattr("src.prompt_builder._build_scene_advanced_options",
                            lambda *a, **k: "")
        monkeypatch.setattr("src.api.session_store.get_issue_scene",
                            lambda *a, **k: ("", None), raising=False)
        prompt = prompt_builder.build_devops_agent_prompt(dict(EVT), [], "", ["coding"],
                                                          agent_type="coding")
        assert "## Plugin Capabilities" in prompt
        assert "无可用插件" in prompt
        assert "degraded" in prompt.lower()

    def test_section_skipped_for_non_executing_agents(self, monkeypatch):
        _patch_collect(monkeypatch, [
            {"name": "@huawei/devkit", "version": "1.0.0", "capabilities": "c",
             "hooks": ["scene_node"], "status": "installed", "health": "healthy",
             "fingerprint": "f", "source": "installed_plugins"},
        ])
        from src import prompt_builder
        prompt = prompt_builder.build_devops_agent_prompt(dict(EVT), [], "", ["issue"],
                                                          agent_type="issue")
        assert "## Plugin Capabilities" not in prompt


class TestPluginNegotiation:

    def test_missing_report_identifies_missing(self):
        from src.domains.runtime.engine.plugin_negotiation import build_missing_plugin_report
        installed = [{"name": "@huawei/devkit", "status": "installed"}]
        report = build_missing_plugin_report(
            ["@huawei/devkit", "@huawei/obs"],
            installed=installed, task_ref="#1090")
        assert report["type"] == "missing_plugin_report"
        assert report["task_ref"] == "#1090"
        assert report["degraded"] is True
        names = [m["name"] for m in report["missing"]]
        assert "@huawei/obs" in names
        assert "@huawei/devkit" not in names
        assert set(report["installed_names"]) == {"@huawei/devkit"}

    def test_install_request_matches_b3_contract(self):
        from src.domains.runtime.engine.plugin_negotiation import build_missing_plugin_report, build_install_request
        report = build_missing_plugin_report(
            [{"name": "@huawei/obs", "reason": "task needs OBS upload"}],
            installed=[], task_ref="#1090")
        request = build_install_request(report, task_ref="#1090")
        assert request["type"] == "plugin_install_request"
        item = request["items"][0]
        assert item["name"] == "@huawei/obs"
        assert item["namespace"] == "@huawei"
        assert "reason" in item and "version" in item and "credentials_required" in item
        assert request["source_task"] == "#1090"
        assert request["channel"] == "confirmation_card"

    def test_submit_uses_unified_queue_without_market_api(self):
        from src.domains.runtime.engine import plugin_negotiation
        request = {"type": "plugin_install_request", "items": [{"name": "@huawei/obs"}],
                   "source_task": "#1090", "channel": "confirmation_card"}
        result = plugin_negotiation.submit_install_request(request)
        assert result["submitted"] is True
        assert result["channel"] == "unified_queue"
        assert "@huawei/obs" in result["queued"]
        assert result["request"] == request

    def test_submit_degrades_to_comment_when_queue_unavailable(self, monkeypatch):
        from src.domains.runtime.engine import plugin_negotiation
        monkeypatch.setattr(
            plugin_negotiation, "_enqueue_unified_queue",
            lambda *a, **k: {"ok": False, "queued": [], "deduped": []})
        request = {"type": "plugin_install_request", "items": [{"name": "@huawei/obs"}],
                   "source_task": "#1090", "channel": "confirmation_card"}
        result = plugin_negotiation.submit_install_request(request)
        assert result["submitted"] is False
        assert result["channel"] == "comment"
        assert result["request"] == request

    def test_submit_uses_market_api_when_available(self, monkeypatch):
        import types
        from src.domains.runtime.engine import plugin_negotiation
        fake = types.ModuleType("src.api.plugin_market")
        fake.create_plugin_install_request = lambda req: {"id": "req-1", "status": "pending_confirm"}
        monkeypatch.setitem(sys.modules, "src.api.plugin_market", fake)
        request = {"type": "plugin_install_request", "items": [{"name": "@huawei/obs"}],
                   "source_task": "#1090", "channel": "confirmation_card"}
        result = plugin_negotiation.submit_install_request(request)
        assert result["submitted"] is True
        assert result["channel"] == "confirmation_card"
        assert result["confirm_ref"]["id"] == "req-1"

    def test_negotiation_comment_visible(self):
        from src.domains.runtime.engine.plugin_negotiation import (
            build_missing_plugin_report, build_install_request, render_negotiation_comment)
        report = build_missing_plugin_report(["@huawei/obs"], installed=[], task_ref="#1090")
        request = build_install_request(report, task_ref="#1090")
        text = render_negotiation_comment(report, request)
        assert "@huawei/obs" in text
        assert "missing_plugin_report" in text
        assert "@[确认]" in text or "确认单" in text
        assert "[degraded]" in text


class TestPluginRecoveryLoop:

    def test_recovery_after_install_next_dispatch_contains_plugin(self, monkeypatch):
        from src.domains.runtime.engine import plugin_state
        from src import prompt_builder
        monkeypatch.setattr("src.prompt_builder._build_scene_advanced_options",
                            lambda *a, **k: "")
        monkeypatch.setattr("src.api.session_store.get_issue_scene",
                            lambda *a, **k: ("", None), raising=False)
        _create_installed_plugins_table()
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM installed_plugins")
            db.commit()
        plugin_state.invalidate_plugin_cache()
        p1 = prompt_builder.build_devops_agent_prompt(dict(EVT), [], "", ["coding"],
                                                      agent_type="coding")
        assert "无可用插件" in p1
        _insert_plugin("@huawei/devkit", version="2.1.0")
        plugin_state.notify_plugin_installed(TEST_REPO, "@huawei/devkit")
        p2 = prompt_builder.build_devops_agent_prompt(dict(EVT), [], "", ["coding"],
                                                      agent_type="coding")
        assert "@huawei/devkit" in p2
        assert "无可用插件" not in p2



def _ensure_runtime_contract_schema():
    with db_lock:
        c = db.cursor()
        cols = {r[1] for r in c.execute("PRAGMA table_info(agent_runtimes)").fetchall()}
        if "installed_plugins" not in cols:
            c.execute("ALTER TABLE agent_runtimes ADD COLUMN installed_plugins TEXT DEFAULT '[]'")
        c.execute(
            "CREATE TABLE IF NOT EXISTS grape_t_plugin ("
            " id INTEGER PRIMARY KEY AUTOINCREMENT,"
            " name TEXT NOT NULL,"
            " display_name TEXT DEFAULT '',"
            " version TEXT DEFAULT '1.0.0',"
            " description TEXT DEFAULT '',"
            " manifest TEXT DEFAULT '{}',"
            " bundled_skills TEXT DEFAULT '[]',"
            " credentials TEXT DEFAULT '[]',"
            " status TEXT DEFAULT 'uninstalled',"
            " scope TEXT DEFAULT 'official',"
            " owner_id TEXT DEFAULT '',"
            " installed_at TEXT DEFAULT '',"
            " created_at TEXT DEFAULT (datetime('now')),"
            " updated_at TEXT DEFAULT (datetime('now')),"
            " UNIQUE (name, scope, owner_id))"
        )
        c.execute(
            "CREATE TABLE IF NOT EXISTS grape_t_plugin_registry ("
            " id TEXT PRIMARY KEY,"
            " name TEXT NOT NULL UNIQUE,"
            " version TEXT DEFAULT '1.0.0',"
            " display_name TEXT DEFAULT '',"
            " description TEXT DEFAULT '',"
            " status TEXT DEFAULT 'installed',"
            " created_at TEXT DEFAULT (datetime('now')))"
        )
        db.commit()


def _mk_registry_plugin(name, status="installed", display="", desc=""):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO grape_t_plugin_registry (id, name, display_name, version,"
            " description, status) VALUES (?,?,?,?,?,?)",
            (uuid.uuid4().hex, name, display or name, "1.0.0",
             desc or f"{name} 能力说明", status))
        db.commit()


def _mk_runtime_row(installed: list) -> int:
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_runtimes (credential_id, name, installed_plugins, status, healthy)"
            " VALUES (0, 'plug-1090-engine', ?, 'online', 1)",
            (json.dumps(installed),))
        rid = c.lastrowid
        db.commit()
    return rid


def _rm_runtime_row(rid):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_runtimes WHERE id=?", (rid,))
        db.commit()


def _cleanup_contract_rows():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_runtimes WHERE name='plug-1090-engine'")
        c.execute("DELETE FROM grape_t_plugin_registry WHERE name LIKE 'plug-1090-%'")
        c.execute("DELETE FROM grape_t_plugin WHERE name LIKE 'plug-1090-%'")
        db.commit()


class TestRealContractSourceChain:

    def setup_method(self):
        _ensure_runtime_contract_schema()
        _cleanup_contract_rows()

    def teardown_method(self):
        _cleanup_contract_rows()

    def test_bound_engine_reads_self_report(self):
        from src.domains.runtime.engine import plugin_state
        _create_installed_plugins_table()
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM installed_plugins WHERE repo_key=?", (TEST_REPO,))
            db.commit()
        rid = _mk_runtime_row([
            {"name": "plug-1090-self", "version": "1.2.0", "status": "installed"},
            "garbage", {"version": "0.1"}, {"name": "  "},
        ])
        try:
            items = plugin_state.get_installed_plugins(TEST_REPO, runtime_id=rid)
            assert [i["name"] for i in items] == ["plug-1090-self"]
            assert items[0]["version"] == "1.2.0"
            assert items[0]["source"] == "runtime_self_report"
            assert "runtime_installed" in items[0]["hooks"]
        finally:
            _rm_runtime_row(rid)

    def test_bound_engine_empty_self_report_is_authoritative(self):
        from src.domains.runtime.engine import plugin_state
        _mk_registry_plugin("plug-1090-registry-only")
        rid = _mk_runtime_row([])
        try:
            items = plugin_state.get_installed_plugins(TEST_REPO, runtime_id=rid)
            assert items == []
        finally:
            _rm_runtime_row(rid)

    def test_bound_engine_malformed_self_report_falls_to_registry(self):
        from src.domains.runtime.engine import plugin_state
        _mk_registry_plugin("plug-1090-fallback")
        rid = _mk_runtime_row([])
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE agent_runtimes SET installed_plugins='not-json' WHERE id=?", (rid,))
            db.commit()
        try:
            items = plugin_state.get_installed_plugins(TEST_REPO, runtime_id=rid)
            assert "plug-1090-fallback" in [i["name"] for i in items]
        finally:
            _rm_runtime_row(rid)

    def test_broadcast_falls_back_to_plugin_registry(self):
        from src.domains.runtime.engine import plugin_state
        with db_lock:
            c = db.cursor()
            c.execute("DROP TABLE IF EXISTS installed_plugins")
            db.commit()
        _mk_registry_plugin("plug-1090-broadcast", display="广播插件", desc="注册表能力")
        items = plugin_state.get_installed_plugins(TEST_REPO)
        names = [i["name"] for i in items]
        assert "plug-1090-broadcast" in names
        item = next(i for i in items if i["name"] == "plug-1090-broadcast")
        assert item["status"] == "installed"
        assert item["capabilities"] == "注册表能力"
        assert item["source"] == "grape_t_plugin_registry"

    def test_registry_ignores_uninstalled(self):
        from src.domains.runtime.engine import plugin_state
        with db_lock:
            c = db.cursor()
            c.execute("DROP TABLE IF EXISTS installed_plugins")
            db.commit()
        _mk_registry_plugin("plug-1090-off", status="uninstalled")
        items = plugin_state.get_installed_plugins(TEST_REPO)
        assert "plug-1090-off" not in [i["name"] for i in items]

    def test_bound_engine_without_self_report_row_falls_to_registry(self):
        from src.domains.runtime.engine import plugin_state
        with db_lock:
            c = db.cursor()
            c.execute("DROP TABLE IF EXISTS installed_plugins")
            db.commit()
        _mk_registry_plugin("plug-1090-lost-engine")
        items = plugin_state.get_installed_plugins(TEST_REPO, runtime_id=9991090)
        assert "plug-1090-lost-engine" in [i["name"] for i in items]

    def test_all_sources_missing_degrades_empty(self):
        from src.domains.runtime.engine import plugin_state
        with db_lock:
            c = db.cursor()
            c.execute("DROP TABLE IF EXISTS installed_plugins")
            db.commit()
        rid = _mk_runtime_row([])
        try:
            items = plugin_state.get_installed_plugins(TEST_REPO, runtime_id=rid)
            assert items == []
        finally:
            _rm_runtime_row(rid)





def _ensure_request_queue_table():
    from src.domains.runtime.schema_ddl import _GRAPE_T_PLUGIN_INSTALL_REQUESTS_DDL
    with db_lock:
        c = db.cursor()
        c.execute(_GRAPE_T_PLUGIN_INSTALL_REQUESTS_DDL)
        db.commit()


def _clean_request_queue():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_t_plugin_install_requests WHERE plugin_name LIKE 'plug-1090-%'")
        db.commit()


def _request_payload(names):
    return {"type": "plugin_install_request",
            "items": [{"name": n, "reason": "required by task"} for n in names],
            "source_task": "#1090", "channel": "confirmation_card"}


class TestRealQueueNegotiation:

    def setup_method(self):
        _ensure_request_queue_table()
        _clean_request_queue()

    def teardown_method(self):
        _clean_request_queue()

    def test_submit_enqueues_unified_queue(self):
        from src.domains.runtime.engine import plugin_negotiation
        result = plugin_negotiation.submit_install_request(
            _request_payload(["plug-1090-obs"]),
            repo_key=TEST_REPO, agent_type="coding")
        assert result["submitted"] is True
        assert result["channel"] == "unified_queue"
        assert result["queued"] == ["plug-1090-obs"]
        with db_lock:
            row = db.cursor().execute(
                "SELECT source, repo_key, agent_type, status FROM grape_t_plugin_install_requests "
                "WHERE plugin_name='plug-1090-obs'").fetchone()
        assert row == ("agent_report", TEST_REPO, "coding", "queued")

    def test_submit_queue_idempotent(self):
        from src.domains.runtime.engine import plugin_negotiation
        first = plugin_negotiation.submit_install_request(
            _request_payload(["plug-1090-dup"]), repo_key=TEST_REPO)
        second = plugin_negotiation.submit_install_request(
            _request_payload(["plug-1090-dup"]), repo_key=TEST_REPO)
        assert first["queued"] == ["plug-1090-dup"]
        assert second["queued"] == []
        assert second["deduped"] == ["plug-1090-dup"]
        with db_lock:
            n = db.cursor().execute(
                "SELECT COUNT(*) FROM grape_t_plugin_install_requests "
                "WHERE plugin_name='plug-1090-dup'").fetchone()[0]
        assert n == 1

    def test_submit_queue_missing_falls_to_comment(self):
        from src.domains.runtime.engine import plugin_negotiation
        with db_lock:
            c = db.cursor()
            c.execute("DROP TABLE IF EXISTS grape_t_plugin_install_requests")
            db.commit()
        result = plugin_negotiation.submit_install_request(
            _request_payload(["plug-1090-none"]), repo_key=TEST_REPO)
        assert result["submitted"] is False
        assert result["channel"] == "comment"
        _ensure_request_queue_table()


UID1090 = 91090


class TestAgentNegotiationEndpoints:

    @pytest.fixture()
    def client(self):
        from fastapi.testclient import TestClient
        from src.api.main import app
        from src.api.deps import get_current_user_or_api_key
        app.dependency_overrides[get_current_user_or_api_key] = lambda: {
            "id": UID1090, "username": "agent1090", "auth_type": "session_token",
            "repo_key": TEST_REPO, "agent_type": "coding", "session_key": "sk-1090"}
        yield TestClient(app)
        app.dependency_overrides.clear()

    def setup_method(self):
        _ensure_runtime_contract_schema()
        _ensure_request_queue_table()
        _clean_request_queue()
        _cleanup_contract_rows()

    def teardown_method(self):
        _clean_request_queue()
        _cleanup_contract_rows()

    def test_report_missing_endpoint_enqueues(self, client):
        resp = client.post("/api/plugins/agent/report-missing", json={
            "missing": [{"name": "plug-1090-obs", "reason": "task needs OBS upload"}],
            "task_ref": "#1090"})
        assert resp.status_code == 200
        data = resp.json()
        assert data["report"]["type"] == "missing_plugin_report"
        assert data["request"]["items"][0]["name"] == "plug-1090-obs"
        assert data["submit"]["channel"] == "unified_queue"
        with db_lock:
            row = db.cursor().execute(
                "SELECT repo_key, agent_type, source FROM grape_t_plugin_install_requests "
                "WHERE plugin_name='plug-1090-obs'").fetchone()
        assert row == (TEST_REPO, "coding", "agent_report")

    def test_report_missing_endpoint_degrades_non_blocking(self, client):
        with db_lock:
            c = db.cursor()
            c.execute("DROP TABLE IF EXISTS grape_t_plugin_install_requests")
            db.commit()
        resp = client.post("/api/plugins/agent/report-missing", json={
            "missing": [{"name": "plug-1090-degraded", "reason": "r"}],
            "task_ref": "#1090"})
        assert resp.status_code == 200
        assert resp.json()["submit"]["channel"] == "comment"
        _ensure_request_queue_table()

    def test_installed_endpoint_returns_current_list(self, client):
        from src.domains.runtime.engine import plugin_state
        _mk_registry_plugin("plug-1090-refreshed", desc="刷新后能力")
        plugin_state._CAP_CACHE[(TEST_REPO, "")] = (time.time(), [])
        resp = client.get("/api/plugins/agent/installed")
        assert resp.status_code == 200
        names = [p["name"] for p in resp.json()["plugins"]]
        assert "plug-1090-refreshed" in names


ACL_REPO_1090 = "gitcode:agent1090/acl-repo"
ACL_UID_OWNER = 91092
ACL_UID_STRANGER = 91093


class TestAgentEndpointRepoAccess:

    @pytest.fixture()
    def acl_client(self):
        from fastapi.testclient import TestClient
        from src.api.main import app
        from src.api.deps import get_current_user_or_api_key
        from src.domains.mgmt.user import db as user_db
        user_db.add_managed_repo(ACL_REPO_1090, "agent1090", "acl-repo")
        user_db.mark_user_repo_join(ACL_UID_OWNER, ACL_REPO_1090, is_join=True, is_admin=True)
        current_uid = {"id": ACL_UID_OWNER}

        def _fake_jwt_user():
            return {"id": current_uid["id"], "username": "agent1090", "auth_type": "jwt"}

        app.dependency_overrides[get_current_user_or_api_key] = _fake_jwt_user
        yield TestClient(app), current_uid
        app.dependency_overrides.clear()

    def setup_method(self):
        _ensure_runtime_contract_schema()
        _ensure_request_queue_table()
        _clean_request_queue()
        _cleanup_contract_rows()

    def teardown_method(self):
        _clean_request_queue()
        _cleanup_contract_rows()

    def test_report_missing_jwt_stranger_403(self, acl_client):
        client, uid = acl_client
        uid["id"] = ACL_UID_STRANGER
        resp = client.post("/api/plugins/agent/report-missing", json={
            "missing": [{"name": "plug-1090-acl"}], "repo_key": ACL_REPO_1090})
        assert resp.status_code == 403, resp.text
        with db_lock:
            row = db.cursor().execute(
                "SELECT COUNT(*) FROM grape_t_plugin_install_requests "
                "WHERE plugin_name='plug-1090-acl'").fetchone()
        assert row[0] == 0

    def test_installed_jwt_stranger_403(self, acl_client):
        client, uid = acl_client
        uid["id"] = ACL_UID_STRANGER
        resp = client.get("/api/plugins/agent/installed", params={"repo_key": ACL_REPO_1090})
        assert resp.status_code == 403, resp.text

    def test_report_missing_jwt_owner_passes_acl(self, acl_client):
        client, _ = acl_client
        resp = client.post("/api/plugins/agent/report-missing", json={
            "missing": [{"name": "plug-1090-acl-owner"}], "repo_key": ACL_REPO_1090})
        assert resp.status_code == 200, resp.text
        assert resp.json()["submit"]["channel"] == "unified_queue"


class TestInstalledScopeUnification:

    @pytest.fixture()
    def token_client_no_repo(self):
        from fastapi.testclient import TestClient
        from src.api.main import app
        from src.api.deps import get_current_user_or_api_key
        app.dependency_overrides[get_current_user_or_api_key] = lambda: {
            "id": UID1090, "username": "agent1090", "auth_type": "session_token",
            "repo_key": "", "agent_type": "coding", "session_key": "sk-1090-norepo"}
        yield TestClient(app)
        app.dependency_overrides.clear()

    def test_installed_session_token_never_falls_back_to_query(self, token_client_no_repo):
        client = token_client_no_repo
        resp = client.get("/api/plugins/agent/installed",
                          params={"repo_key": "gitcode:other/repo-x"})
        assert resp.status_code == 200, resp.text
        assert resp.json()["repo_key"] == ""


class TestSubmitDebugLogging:

    def test_market_exception_emits_debug_log(self, monkeypatch, caplog):
        from src.domains.runtime.engine import plugin_negotiation
        import types

        def _boom(request):
            raise RuntimeError("market down")

        fake = types.ModuleType("src.api.plugin_market")
        fake.create_plugin_install_request = _boom
        monkeypatch.setitem(sys.modules, "src.api.plugin_market", fake)
        with caplog.at_level("DEBUG", logger="src.domains.runtime.engine.plugin_negotiation"):
            result = plugin_negotiation.submit_install_request(
                {"type": "plugin_install_request", "items": []})
        assert result["channel"] in ("unified_queue", "comment")
        assert any(r.levelno == 10 and "market down" in r.getMessage()
                   for r in caplog.records)


class TestPromptNegotiationGuidance:

    def _prompt(self, monkeypatch, items):
        _patch_collect(monkeypatch, items)
        from src import prompt_builder
        return prompt_builder.build_devops_agent_prompt(dict(EVT), [], "", ["coding"],
                                                        agent_type="coding")

    def test_guidance_names_report_endpoint(self, monkeypatch):
        prompt = self._prompt(monkeypatch, [])
        assert "/api/plugins/agent/report-missing" in prompt
        assert "GRAPE_SESSION_TOKEN" in prompt
        assert "report_missing" in prompt or "report-missing" in prompt

    def test_guidance_names_refresh_endpoint(self, monkeypatch):
        prompt = self._prompt(monkeypatch, [])
        assert "/api/plugins/agent/installed" in prompt

    def test_guidance_requires_user_confirmation(self, monkeypatch):
        prompt = self._prompt(monkeypatch, [])
        assert "confirmation" in prompt.lower()
        assert "do NOT fail or block" in prompt
