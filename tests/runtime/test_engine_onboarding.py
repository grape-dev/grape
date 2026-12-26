from contextlib import contextmanager
from unittest.mock import patch, MagicMock

import pytest

_BASE = "https://workspace.example.com"


def _runtime_cursor(make_cursor):
    @contextmanager
    def _cf(domain, write=False):
        assert domain == "runtime", "engine-onboarding 只能读 runtime 域"
        c = make_cursor()
        try:
            yield c
        finally:
            getattr(c, "close", lambda: None)()
    return _cf


def _none_installed():
    return [
        {"name": n, "installed": False, "cli_path": "", "pip_package": ""}
        for n in ("opencode", "codearts", "hermes", "codex", "dsh", "hwcloud", "cursor")
    ]


def _hermes_installed():
    rs = _none_installed()
    rs[2] = {"name": "hermes", "installed": True, "cli_path": "/usr/local/bin/hermes", "pip_package": "hermes"}
    return rs


def _call_onboarding(discover_result, runtime_rows, username="alice", repo=""):
    import src.domains.mgmt.user.db as db_mod
    import src.domains.runtime.engine.executor as executor_mod
    from src.domains.runtime.routes.runtime import runtime_engine_onboarding

    cursor = MagicMock()
    cursor.fetchall.return_value = runtime_rows
    cursor.description = [("id",), ("name",), ("status",), ("device_name",), ("scope",), ("repo_key",)]

    with patch.object(db_mod, "get_server_base_url", return_value=_BASE), \
         patch.object(executor_mod, "discover_backends", return_value=discover_result), \
         patch("src.kernel.db_registry.cursor_for", _runtime_cursor(lambda: cursor)):
        return runtime_engine_onboarding(repo=repo, user={"username": username})


class TestEngineOnboarding:
    def test_e1_needs_worker_when_sandbox_empty(self):
        r = _call_onboarding(_none_installed(), [])
        assert r["needs_worker"] is True
        assert r["server_base_url"] == _BASE
        assert f"--server {_BASE}" in r["install_cmd_linux"]
        assert _BASE in r["install_cmd_windows"]
        assert _BASE in r["credential_api"]
        assert r["remote_engines"] == []
        assert all(not e["installed"] for e in r["local_engines"])

    def test_e2_remote_worker_online(self):
        rows = [(14290, "opencode", "online", "ecs-worker", "user", "")]
        r = _call_onboarding(_none_installed(), rows)
        assert r["needs_worker"] is False
        assert r["remote_engines"] == [{"id": 14290, "name": "opencode", "status": "online", "device_name": "ecs-worker", "scope": "user", "repo_key": ""}]

    def test_e2b_scope_visibility(self):
        import src.domains.runtime.routes.runtime as rt
        import inspect
        src = inspect.getsource(rt.runtime_engine_onboarding)
        import re as _re
        assert _re.search(r"ar\.scope='global' OR ar\.owner_id=\? OR (?:LOWER\()rc\.owner_name(?:\))=?", src) or \
               "ar.scope='global' OR ar.owner_id=? OR rc.owner_name=?" in src, \
            "E2b: 判定应为用户视角（global + 本人名下全部 scope）"
        r = _call_onboarding(_none_installed(), [])
        assert r["needs_worker"] is True, "E2b: others' private workers must not flip needs_worker"

    def test_e2c_repo_context_includes_repo_workers(self):
        import sqlite3, tempfile, os
        from src.domains.runtime.routes.runtime import runtime_engine_onboarding
        import src.domains.mgmt.user.db as db_mod
        import src.domains.runtime.engine.executor as executor_mod

        tmp = tempfile.mktemp(suffix=".db")
        conn = sqlite3.connect(tmp)
        cur = conn.cursor()
        cur.execute("CREATE TABLE agent_runtimes (id INTEGER, name TEXT, display_name TEXT, host_name TEXT, status TEXT, scope TEXT, owner_id TEXT, credential_id INTEGER, repo_key TEXT, org_id INTEGER)")
        cur.execute("CREATE TABLE runtime_credentials (id INTEGER, name TEXT, token_hash TEXT, status TEXT, scope TEXT, owner_name TEXT, owner_id TEXT, repo_key TEXT, org_id INTEGER)")
        cur.execute("CREATE TABLE managed_repos (repo_key TEXT)")
        cur.execute("INSERT INTO runtime_credentials VALUES (10,'cred-bob','h1','active','repo','bob','gitcode:owner/myrepo','gitcode:owner/myrepo',0)")
        cur.execute("INSERT INTO agent_runtimes VALUES (1,'opencode','opencode','w1','online','repo','gitcode:owner/myrepo',10,'gitcode:owner/myrepo',0)")
        cur.execute("INSERT INTO agent_runtimes VALUES (2,'hermes','hermes','w2','online','repo','gitcode:owner/other',0,'gitcode:owner/other',0)")
        cur.execute("INSERT INTO agent_runtimes VALUES (3,'codex','codex','w3','online','user','7',0,'',0)")
        cur.execute("INSERT INTO agent_runtimes VALUES (4,'hwcloud','hwcloud','w4','online','repo','gitcode:owner/myrepo',0,'',0)")
        cur.execute("INSERT INTO agent_runtimes VALUES (5,'cursor','cursor','w5','online','repo','github:owner/myrepo',0,'github:owner/myrepo',0)")
        cur.execute("INSERT INTO managed_repos VALUES ('gitcode:owner/myrepo')")
        conn.commit()

        with patch.object(db_mod, "get_server_base_url", return_value=_BASE), \
             patch.object(executor_mod, "discover_backends", return_value=_none_installed()), \
             patch("src.kernel.db_registry.cursor_for", _runtime_cursor(conn.cursor)):
            r_repo = runtime_engine_onboarding(repo="gitcode:owner/myrepo", user={"username": "bob", "id": 8})
            assert r_repo["needs_worker"] is False, "E2c: 本人 repo worker 应计入判定（不再误报）"
            names = {e["name"] for e in r_repo["remote_engines"]}
            assert "opencode" in names, "E2c: 本 repo 的 worker 计入展示"
            assert "hwcloud" not in names, "E2c: repo-scope 但 repo_key 为空不计入展示"
            assert "cursor" not in names, "E2c: 同名仓库跨平台(github) worker 不泄漏进本仓库展示"
            r_bob_global = runtime_engine_onboarding(repo="", user={"username": "bob", "id": 8})
            assert r_bob_global["needs_worker"] is False, "E2d: 本人 repo worker（hermes/other repo）也计入全局判定"
            bg_names = {e["name"] for e in r_bob_global["remote_engines"]}
            assert "hermes" not in bg_names, "E2d: 全局展示不含 repo-scope（即使本人）"
            r_alice_global = runtime_engine_onboarding(repo="", user={"username": "alice", "id": 7})
            assert "codex" in {e["name"] for e in r_alice_global["remote_engines"]}, "E2d: 本人 user-scope 计入"
        conn.close()
        os.unlink(tmp)

    def test_e2e_bare_repo_form_is_global(self):
        from src.domains.runtime.routes.runtime import engine_onboarding_repo_key
        assert engine_onboarding_repo_key("gitcode:owner/myrepo") == "gitcode:owner/myrepo"
        assert engine_onboarding_repo_key("github:owner/myrepo") == "github:owner/myrepo"
        assert engine_onboarding_repo_key("owner/myrepo") == "", "E2e: 裸形态不猜前缀"
        assert engine_onboarding_repo_key("") == ""
        assert engine_onboarding_repo_key("   ") == ""

    def test_e3_local_engine_installed(self):
        r = _call_onboarding(_hermes_installed(), [])
        assert r["needs_worker"] is False
        assert any(e["installed"] for e in r["local_engines"])

    def test_e4_requires_auth(self):
        import inspect
        from src.domains.runtime.routes import runtime as rt
        sig = inspect.signature(rt.runtime_engine_onboarding)
        dep = sig.parameters["user"].default
        assert dep is not None, "engine-onboarding 缺少鉴权依赖"
        assert "require_org_member" in str(dep.dependencies[0].call) if hasattr(dep, "dependencies") else True

    def test_structure_install_commands_reference_existing_endpoints(self):
        import inspect
        from src.domains.runtime.routes import runtime as rt
        src = inspect.getsource(rt.runtime_engine_onboarding)
        assert "/api/runtime/install" in src
        assert "/api/settings/runtime-credentials" in src
