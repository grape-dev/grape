
import os

import sqlite3

import sys

import uuid

import pytest

from fastapi.testclient import TestClient

from unittest.mock import patch

from src.api.main import app

from src.kernel.session_manager import db, db_lock

from src.domains.mgmt.user import db as user_db

client = TestClient(app)

class TestPythonVersionCheck:
    def test_3_9_exits(self):
        from src.api.version_check import ensure_python_version
        with pytest.raises(SystemExit) as ei:
            ensure_python_version(version_info=(3, 9, 19))
        assert ei.value.code == 1

    def test_3_10_ok(self):
        from src.api.version_check import ensure_python_version
        ensure_python_version(version_info=(3, 10, 0))

    def test_3_12_ok(self):
        from src.api.version_check import ensure_python_version
        ensure_python_version(version_info=(3, 12, 1))

    def test_declared_min_is_310(self):
        from src.api.version_check import _MIN_PYTHON
        assert _MIN_PYTHON == (3, 10)

    def test_pyproject_declares_310(self):
        root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        with open(os.path.join(root, "pyproject.toml"), encoding="utf-8") as f:
            content = f.read()
        assert ">=3.10" in content or ">= 3.10" in content

    def test_doctor_rejects_39(self):
        sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "doctor_preflight", os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "scripts", "doctor.py"))
        with open(os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "scripts", "doctor.py"), encoding="utf-8") as f:
            src = f.read()
        assert ">= 3.10" in src
        assert "主服务需要 >= 3.10" in src

class TestServerBaseUrl:
    def test_configured_public(self):
        from src.domains.mgmt.user.db import is_server_base_url_configured, get_server_base_url_warning
        with patch("src.kernel.config.read_server_config",
                   return_value={"server_base_url": "https://grape.example.com"}):
            assert is_server_base_url_configured() is True
            assert get_server_base_url_warning() == ""

    def test_loopback_not_configured(self):
        from src.domains.mgmt.user.db import is_server_base_url_configured, get_server_base_url_warning
        with patch("src.kernel.config.read_server_config",
                   return_value={"server_base_url": "http://localhost:3000"}):
            assert is_server_base_url_configured() is False
            assert "回环" in get_server_base_url_warning() or "localhost" in get_server_base_url_warning()

    def test_empty_not_configured(self):
        from src.domains.mgmt.user.db import is_server_base_url_configured, get_server_base_url_warning
        with patch("src.kernel.config.read_server_config", return_value={}), \
             patch("src.domains.mgmt.user.db.get_meta_value", return_value=""):
            assert is_server_base_url_configured() is False
            assert get_server_base_url_warning() != ""

    def test_meta_fallback_configured(self):
        from src.domains.mgmt.user.db import is_server_base_url_configured
        with patch("src.kernel.config.read_server_config", return_value={}), \
             patch("src.domains.mgmt.user.db.get_meta_value", return_value="https://worker.example.com"):
            assert is_server_base_url_configured() is True

    def test_health_reports_configuration(self):
        with patch("src.kernel.config.read_server_config",
                   return_value={"server_base_url": "https://grape.example.com"}):
            r = client.get("/api/health")
        data = r.json()
        assert data["server_base_url_configured"] is True
        assert data["server_base_url_warning"] == ""

    def test_health_warns_when_unconfigured(self):
        with patch("src.kernel.config.read_server_config", return_value={}), \
             patch("src.domains.mgmt.user.db.get_meta_value", return_value=""):
            r = client.get("/api/health")
        data = r.json()
        assert data["server_base_url_configured"] is False
        assert data["server_base_url_warning"]

class TestDbTables:
    def test_pipeline_instances_in_new_tables(self):
        from src.api import db_setup
        names = [n for n, _ in db_setup._NEW_TABLES]
        assert "pipeline_instances" in names
        assert "issue_state" in names

    def test_pipeline_instances_created(self):
        with db_lock:
            rows = db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='pipeline_instances'").fetchall()
        assert rows, "pipeline_instances 表应已由 db_setup 创建"

    def test_pipeline_instances_has_repo_key_column(self):
        with db_lock:
            cols = [r[1] for r in db.execute("PRAGMA table_info(pipeline_instances)").fetchall()]
        assert "repo_key" in cols

    def test_probe_existing_tables_skips_missing(self):
        from src.domains.runtime.onboarding import _probe_existing_tables
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE events (repo_key TEXT)")
        existing = _probe_existing_tables(conn.cursor())
        assert "events" in existing
        assert "pipeline_instances" not in existing

    def test_cleanup_stale_repo_data_no_crash(self):
        from src.domains.runtime.onboarding import cleanup_stale_repo_data
        rk = f"gitcode:issue455-{uuid.uuid4().hex[:6]}"
        cleanup_stale_repo_data(rk)

class _FakeReqResp:
    def __init__(self, payload: dict):
        self._payload = payload

    def json(self):
        return self._payload

    def raise_for_status(self):
        pass

def _save_state(provider="github"):
    state = "test-state-455-" + uuid.uuid4().hex[:8]
    user_db.save_oauth_state(state, provider, {})
    return state

def _gid():
    return str(20_000_000 + uuid.uuid4().int % 100_000_000)

def _cleanup_gh(username: str, gid: str):
    from src.domains.mgmt.auth.grape_account_db import get_grape_account_by_username, soft_delete_account, delete_external_identity
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM unified_user_mapping WHERE github_login=?", (username,))
        db.commit()
    acc = get_grape_account_by_username(username)
    if acc:
        delete_external_identity(acc["id"], "github")
        soft_delete_account(acc["id"])

class TestGithubOAuthReadback:
    def test_account_readback_failure_redirects_error(self):
        uname = "gh_rb_" + uuid.uuid4().hex[:6]
        gid = _gid()
        state = _save_state("github")
        with patch("src.domains.mgmt.user.db.get_meta_value", return_value="x"), \
             patch("requests.post", return_value=_FakeReqResp({"access_token": "at", "refresh_token": "rt"})), \
             patch("requests.get", return_value=_FakeReqResp({"id": gid, "login": uname, "name": "新用户"})), \
             patch("src.kernel.config.is_user_allowed", return_value=True), \
             patch("src.domains.mgmt.routes.grape_auth.create_grape_account_oauth",
                   return_value={"id": 900002, "username": uname, "email": ""}), \
             patch("src.domains.mgmt.routes.grape_auth.get_grape_account_by_id", return_value=None):
            r = client.get("/api/auth/callback/github", params={"state": state, "code": "c"}, follow_redirects=False)
        assert r.status_code == 302
        assert "oauth_error" in r.headers.get("location", "")

    def test_binding_readback_failure_rolls_back_and_redirects_error(self):
        uname = "gh_rb_bind_" + uuid.uuid4().hex[:6]
        gid = _gid()
        state = _save_state("github")
        real_create = pytest.importorskip("src.domains.mgmt.routes.grape_auth").create_grape_account_oauth
        with patch("src.domains.mgmt.user.db.get_meta_value", return_value="x"), \
             patch("requests.post", return_value=_FakeReqResp({"access_token": "at", "refresh_token": "rt"})), \
             patch("requests.get", return_value=_FakeReqResp({"id": gid, "login": uname, "name": "新用户"})), \
             patch("src.kernel.config.is_user_allowed", return_value=True), \
             patch("src.domains.mgmt.routes.grape_auth.create_grape_account_oauth") as m_create, \
             patch("src.domains.mgmt.auth.grape_account_db.get_external_identity", return_value=None), \
             patch("src.domains.mgmt.routes.grape_auth.soft_delete_account") as m_rollback:
            m_create.return_value = None
            from src.domains.mgmt.auth.grape_account_db import create_grape_account_oauth as _real_create
            _acc = _real_create(username=uname, email="", provider="github")
            assert _acc, "预置账号创建失败"
            m_create.return_value = _acc
            r = client.get("/api/auth/callback/github", params={"state": state, "code": "c"}, follow_redirects=False)
        assert r.status_code == 302
        assert "oauth_error" in r.headers.get("location", "")
        m_rollback.assert_called_once()

    def test_success_github_auto_create_readback_ok(self):
        uname = "gh_rb_ok_" + uuid.uuid4().hex[:6]
        gid = _gid()
        state = _save_state("github")
        with patch("src.domains.mgmt.user.db.get_meta_value", return_value="x"), \
             patch("requests.post", return_value=_FakeReqResp({"access_token": "at", "refresh_token": "rt"})), \
             patch("requests.get", return_value=_FakeReqResp({"id": gid, "login": uname, "name": "新用户"})), \
             patch("src.kernel.config.is_user_allowed", return_value=True):
            r = client.get("/api/auth/callback/github", params={"state": state, "code": "c"}, follow_redirects=False)
        assert r.status_code == 302
        assert "exchange_code=" in r.headers.get("location", "")
        _cleanup_gh(uname, gid)

    def test_readback_only_for_github(self):
        uname = "gc_rb_" + uuid.uuid4().hex[:6]
        gid = _gid()
        state = _save_state("gitcode")
        with patch("src.domains.mgmt.user.db.get_meta_value", return_value="x"), \
             patch("requests.post", return_value=_FakeReqResp({"access_token": "at", "refresh_token": "rt"})), \
             patch("requests.get", return_value=_FakeReqResp({"id": gid, "login": uname, "nickname": "新用户"})), \
             patch("src.kernel.config.is_user_allowed", return_value=True):
            r = client.get("/api/auth/callback/gitcode", params={"state": state, "code": "c"}, follow_redirects=False)
        assert r.status_code == 302
        assert "exchange_code=" in r.headers.get("location", "")
        _cleanup_gh(uname, gid)

class TestHost502Detail:

    def test_500_retryable(self):
        from src.domains.mgmt.routes.repos import _host_502_detail
        d = _host_502_detail("github_host", RuntimeError("GitHub API POST https://api.github.com/x failed (500): boom"))
        assert d["code"] == 502
        assert d["retryable"] is True
        assert d["upstream"]["status"] == 500
        assert d["upstream"]["stage"] == "github_host"
        assert "UPSTREAM_GITHUB_HOST_500" == d["error_code"]
        assert "retry_hint" in d

    def test_403_not_retryable(self):
        from src.domains.mgmt.routes.repos import _host_502_detail
        d = _host_502_detail("gitcode_user", RuntimeError("GitCode API GET https://gitcode.com/x failed (403): no"))
        assert d["retryable"] is False
        assert d["upstream"]["status"] == 403

    def test_network_retryable(self):
        from src.domains.mgmt.routes.repos import _host_502_detail
        d = _host_502_detail("host_setup", RuntimeError("Cannot reach GitHub API: timed out"))
        assert d["retryable"] is True
        assert d["upstream"]["status"] is None

    def test_upstream_status_extractor(self):
        from src.domains.mgmt.routes.repos import _upstream_status_code
        assert _upstream_status_code(RuntimeError("GitHub API GET u failed (502): x")) == 502
        assert _upstream_status_code(RuntimeError("random message")) == 0

class _FakeHostResp:
    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload

    def raise_for_status(self):
        pass

class TestGithubHostPermissionPrecheck:

    def _base_mocks(self, monkeypatch, invoke_precheck=True):
        import src.domains.mgmt.routes.repos as repos_mod
        monkeypatch.setattr("src.domains.mgmt.user.db.get_webhook_url", lambda: "https://grape.topxtopx.com/webhook/gitcode")
        monkeypatch.setattr("src.api.session_store.ensure_default_agent_sessions", lambda *a, **k: None)
        if invoke_precheck:
            monkeypatch.setattr("src.domains.mgmt.routes.repos.with_oauth_token",
                                lambda user, provider, fn, *a, **k: fn("real_tok"))
        else:
            monkeypatch.setattr("src.domains.mgmt.routes.repos.with_oauth_token", lambda *a, **k: None)
        monkeypatch.setattr("src.domains.mgmt.user.db.get_global_github_bot_token", lambda: "")
        monkeypatch.setattr("src.domains.mgmt.user.db.get_global_github_bot_username", lambda: "")
        def _f(username, user_id=0, provider="gitcode"):
            return "gh_tok" if provider == "github" else "gc_tok"
        monkeypatch.setattr("src.domains.mgmt.routes.repos.get_user_token_for", _f)
        monkeypatch.setattr("src.api.deps.get_user_token_for", _f)
        monkeypatch.setattr("src.domains.mgmt.user.repo_manager.setup_github_webhook", lambda *a, **k: 101)
        monkeypatch.setattr("src.domains.mgmt.user.repo_manager.find_existing_github_webhook", lambda *a, **k: None)
        return repos_mod

    def _host(self):
        from src.api.deps import require_no_session_token
        app.dependency_overrides[require_no_session_token] = lambda: {
            "id": 2, "username": "Jason7602", "login_provider": "gitcode"}
        try:
            return client.post("/api/repos/host?provider=github",
                               json={"full_name": "Jason7602/permtest"},
                               headers={"Authorization": "Bearer fake-jwt"})
        finally:
            app.dependency_overrides.clear()

    def test_upstream_403_returns_403_permission_denied(self, monkeypatch):
        self._base_mocks(monkeypatch)
        monkeypatch.setattr("src.domains.mgmt.vcs.GitHubProvider.get_user_login",
            lambda self, token: (_ for _ in ()).throw(RuntimeError("GitHub API GET https://api.github.com/user failed (403): Forbidden")))
        def _gh_req(method, url, token=""):
            raise RuntimeError("GitHub API GET " + url + " failed (403): Forbidden")
        monkeypatch.setattr("src.domains.mgmt.user.repo_manager._github_req", _gh_req)
        r = self._host()
        assert r.status_code == 403, r.text
        assert r.json()["detail"]["error_code"] == "TOKEN_PERMISSION_INSUFFICIENT"

    def test_upstream_404_returns_404(self, monkeypatch):
        self._base_mocks(monkeypatch)
        monkeypatch.setattr("src.domains.mgmt.vcs.GitHubProvider.get_user_login",
            lambda self, token: (_ for _ in ()).throw(RuntimeError("GitHub API GET https://api.github.com/user failed (404): Not Found")))

        def _gh_req(method, url, token=""):
            raise RuntimeError("GitHub API GET " + url + " failed (404): Not Found")
        monkeypatch.setattr("src.domains.mgmt.user.repo_manager._github_req", _gh_req)
        r = self._host()
        assert r.status_code == 404, r.text
        assert r.json()["detail"]["error_code"] == "REPO_NOT_FOUND"

    def test_non_owner_non_admin_returns_403(self, monkeypatch):
        self._base_mocks(monkeypatch)

        def _gh_req(method, url, token=""):
            if url.endswith("/user"):
                return {"login": "OtherUser"}
            return {"permission": "read", "role_name": ""}
        monkeypatch.setattr("src.domains.mgmt.user.repo_manager._github_req", _gh_req)
        r = self._host()
        assert r.status_code == 403, r.text
        assert r.json()["detail"]["error_code"] == "PERMISSION_DENIED"

    def test_owner_continues_success(self, monkeypatch):
        self._base_mocks(monkeypatch)

        def _gh_req(method, url, token=""):
            if url.endswith("/user"):
                return {"login": "Jason7602"}
            return {"owner": {"login": "Jason7602"}, "permissions": {"admin": True, "push": True}}
        monkeypatch.setattr("src.domains.mgmt.user.repo_manager._github_req", _gh_req)
        r = self._host()
        assert r.status_code == 200, r.text

    def test_network_error_does_not_block(self, monkeypatch):
        self._base_mocks(monkeypatch)
        monkeypatch.setattr("src.domains.mgmt.vcs.GitHubProvider.get_user_login",
            lambda self, token: (_ for _ in ()).throw(RuntimeError("Cannot reach GitHub API: timed out")))
        r = self._host()
        assert r.status_code == 200, r.text

    def test_unknown_permission_does_not_block(self, monkeypatch):
        self._base_mocks(monkeypatch, invoke_precheck=False)
        r = self._host()
        assert r.status_code == 200, r.text

    def test_i18n_keys_present(self):
        import json as _json
        root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        for lang in ("zh", "en"):
            with open(os.path.join(root, "src", "api", "frontend", "shell", "locales", lang, "repos.json"), encoding="utf-8") as f:
                data = _json.load(f)
            assert data["host"]["permission_denied"]
            assert data["host"]["upstream_error"]
            assert data["host"]["repo_not_found"]

def _proc(returncode, stderr=""):
    import subprocess
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout="", stderr=stderr)

class TestRepogitRetry:
    def test_network_error_detected(self):
        from src.domains.runtime.engine.repogit import _is_git_network_error
        assert _is_git_network_error(_proc(128, "fatal: unable to access 'https://x': Failed to connect")) is True
        assert _is_git_network_error(_proc(128, "fatal: unable to access: HTTP/2 stream 0 was not cleanly closed")) is True
        assert _is_git_network_error(_proc(128, "fatal: early EOF")) is True
        assert _is_git_network_error(_proc(128, "fatal: Could not read from remote repository")) is True

    def test_auth_error_not_retried(self):
        from src.domains.runtime.engine.repogit import _is_git_network_error
        assert _is_git_network_error(_proc(128, "fatal: unable to access: The requested URL returned error: 403")) is False
        assert _is_git_network_error(_proc(128, "fatal: Authentication failed for 'https://x/'")) is False

    def test_success_immediate(self):
        from src.domains.runtime.engine.repogit import _run_git_retry
        with patch("src.domains.runtime.engine.repogit._run_git") as m:
            m.return_value = _proc(0)
            r = _run_git_retry(["fetch"], token="t", retries=3, base_delay=0)
        assert r.returncode == 0
        assert m.call_count == 1

    def test_network_error_retries_then_success(self):
        from src.domains.runtime.engine.repogit import _run_git_retry
        with patch("src.domains.runtime.engine.repogit._run_git") as m:
            m.side_effect = [
                _proc(128, "fatal: unable to access 'https://x': Failed to connect"),
                _proc(128, "fatal: early EOF"),
                _proc(0),
            ]
            r = _run_git_retry(["fetch"], token="t", retries=3, base_delay=0)
        assert r.returncode == 0
        assert m.call_count == 3

    def test_network_error_exhausts_returns_last(self):
        from src.domains.runtime.engine.repogit import _run_git_retry
        with patch("src.domains.runtime.engine.repogit._run_git") as m:
            m.return_value = _proc(128, "fatal: unable to access: Connection timed out")
            r = _run_git_retry(["fetch"], token="t", retries=2, base_delay=0)
        assert r.returncode == 128
        assert m.call_count == 2

    def test_4xx_fast_fail_single_attempt(self):
        from src.domains.runtime.engine.repogit import _run_git_retry
        with patch("src.domains.runtime.engine.repogit._run_git") as m:
            m.return_value = _proc(128, "fatal: unable to access: The requested URL returned error: 403")
            r = _run_git_retry(["fetch"], token="t", retries=3, base_delay=0)
        assert r.returncode == 128
        assert m.call_count == 1

    def test_ensure_repo_base_uses_retry(self):
        import inspect
        from src.domains.runtime.engine import repogit
        src = inspect.getsource(repogit.ensure_repo_base)
        assert "_run_git_retry" in src

class TestWorkerPackageRetry:
    def test_network_error_retries_then_success(self):
        import subprocess as _sp
        from src.kernel.worker_package import _git_retry
        with patch("src.kernel.worker_package._git") as m:
            m.side_effect = [
                _sp.CalledProcessError(128, ["git"], stderr="fatal: unable to access 'https://x': Failed to connect"),
                _sp.CalledProcessError(128, ["git"], stderr="fatal: early EOF"),
                None,
            ]
            _git_retry(["clone", "https://x", "/tmp/x"], retries=3, base_delay=0)
        assert m.call_count == 3

    def test_4xx_fast_fail(self):
        import subprocess as _sp
        import pytest as _pytest
        from src.kernel.worker_package import _git_retry
        with patch("src.kernel.worker_package._git") as m:
            m.side_effect = _sp.CalledProcessError(
                128, ["git"], stderr="fatal: unable to access: The requested URL returned error: 403")
            with _pytest.raises(_sp.CalledProcessError):
                _git_retry(["clone", "https://x", "/tmp/x"], retries=3, base_delay=0)
        assert m.call_count == 1

class TestChecklistDoc:
    def test_docs_checklist_exists(self):
        root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        path = os.path.join(root, "docs", "0-to-1-checklist.md")
        assert os.path.isfile(path), "docs/0-to-1-checklist.md 应存在"
        with open(path, encoding="utf-8") as f:
            content = f.read()
        assert "Python" in content
        assert "server_base_url" in content
        assert "oauth-providers" in content

    def test_readme_links_checklist(self):
        root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        for name in ("README.md", "README.zh.md"):
            with open(os.path.join(root, name), encoding="utf-8") as f:
                assert "docs/0-to-1-checklist.md" in f.read(), f"{name} 应链接自检清单"
