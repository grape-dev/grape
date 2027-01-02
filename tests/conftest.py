from __future__ import annotations

import pytest
import os
import sys
import base64

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

_TEST_DB_PATH = os.environ.get("GRAPE_TEST_DB_PATH") or os.path.join(
    ROOT, "data", "test_sessions.db")
os.environ["DEVOPS_DB_PATH"] = _TEST_DB_PATH
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"
os.environ.setdefault("DEVOPS_DB_JOURNAL_MODE", "delete")
for _k in ("DEVOPS_DB_HOST", "DEVOPS_DB_PORT", "DEVOPS_DB_USER", "DEVOPS_DB_PASSWORD", "DEVOPS_DB_NAME"):
    os.environ.pop(_k, None)
os.environ["DEVOPS_WORKSPACE_DIR"] = os.path.join(ROOT, "data", "test_workspaces")
os.environ["OBS_LOG_DB"] = "0"
os.environ["OBS_WEBHOOK_REJECTS"] = "sync"
os.environ["OBS_RUNTIME_CRED_REJECTS"] = "sync"
os.environ["GRAPE_AUDIT_ENABLED"] = "0"
if not os.environ.get("GRAPE_DB_ENCRYPTION_KEY"):
    os.environ["GRAPE_DB_ENCRYPTION_KEY"] = base64.urlsafe_b64encode(os.urandom(32)).decode()

if not os.environ.get("GRAPE_PYTEST_NESTED"):
    for _suffix in ("", "-wal", "-shm"):
        try:
            os.remove(os.environ["DEVOPS_DB_PATH"] + _suffix)
        except OSError:
            pass


collect_ignore_glob = ["api/playwright/*.py"]


@pytest.fixture(scope="session", autouse=True)
def _bind_kernel_ports(_ensure_test_db):
    from src.api.contracts_wiring import ensure_bound

    ensure_bound()
    yield


@pytest.fixture(scope="session", autouse=True)
def _ensure_test_db():
    from src.api.db_setup import init_database
    init_database()
    from src.domains.mgmt.user.db import set_meta_value as _set_meta
    _set_meta("admin_pwd_initial", "0")
    yield



@pytest.fixture(scope="session", autouse=True)
def _ensure_help_page_generated(tmp_path_factory):
    from src.kernel.help_page_gen import generate as _gen_help_page

    _tmp_out = tmp_path_factory.mktemp("help_page") / "help.html"
    _gen_help_page(out_path=_tmp_out)
    yield


@pytest.fixture(scope="function", autouse=True)
def _reset_db_path():
    os.environ["DEVOPS_DB_PATH"] = _TEST_DB_PATH
    yield


@pytest.fixture(scope="function", autouse=True)
def _reset_schema_probe_cache():
    try:
        from src.domains.runtime import schema_probe
        schema_probe.clear_schema_cache()
    except Exception:
        yield
        return
    schema_probe.clear_schema_cache()
    yield
    schema_probe.clear_schema_cache()


@pytest.fixture(scope="function", autouse=True)
def _reset_user_attribution_cache():
    try:
        from src.domains.runtime.issues_center import clear_attribution_cache
    except Exception:
        yield
        return
    clear_attribution_cache()
    yield
    clear_attribution_cache()


@pytest.fixture(scope="function", autouse=True)
def _reset_pr_subscription_cache():
    try:
        from src.domains.runtime.routes.issues import _pr_sub_cache_clear
    except Exception:
        yield
        return
    _pr_sub_cache_clear()
    yield
    _pr_sub_cache_clear()


@pytest.fixture(scope="function", autouse=True)
def _reset_scene_cache():
    try:
        from src.domains.runtime.pipeline import scene_cache
    except Exception:
        yield
        return
    scene_cache.invalidate_scene_cache()
    yield
    scene_cache.invalidate_scene_cache()


@pytest.fixture(autouse=True)
def _isolate_src_modules_and_env():
    import sys as _sys

    keys = ("DEVOPS_DB_PATH", "DEVOPS_DB_BACKEND")
    saved_mods = {k: v for k, v in list(_sys.modules.items())
                  if k == "src" or k.startswith("src.")}
    saved_env = {k: os.environ.get(k) for k in keys}
    yield
    for k in [k for k in list(_sys.modules) if k == "src" or k.startswith("src.")]:
        if k not in saved_mods:
            _gone = _sys.modules.pop(k, None)
            _parent, _, _child = k.rpartition(".")
            _pkg = _sys.modules.get(_parent) if _parent else None
            if _pkg is not None and getattr(_pkg, _child, None) is _gone:
                try:
                    delattr(_pkg, _child)
                except Exception:
                    pass
    import types as _types
    for _pname, _pkg in list(_sys.modules.items()):
        if not (_pname == "src" or _pname.startswith("src.")):
            continue
        _ns = getattr(_pkg, "__dict__", None)
        if not isinstance(_ns, dict):
            continue
        for _attr, _val in list(_ns.items()):
            if _attr.startswith("__") or not isinstance(_val, _types.ModuleType):
                continue
            _modname = getattr(_val, "__name__", "") or ""
            if _modname and _modname != _pname and _sys.modules.get(_modname) is not _val:
                try:
                    delattr(_pkg, _attr)
                except Exception:
                    pass
    _sys.modules.update(saved_mods)
    for k, v in saved_env.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v


@pytest.fixture(autouse=True)
def _reset_gsb_lb_state():
    try:
        from src.kernel.gsb import client as _gsb_client
        from src.kernel.gsb.client import reset_instance_cache

        _gsb_client._RR_CURSOR.clear()
        reset_instance_cache()
    except Exception:
        pass
    try:
        from src.kernel.gsb import route_config as _route_config

        _route_config.reset_cache()
    except Exception:
        pass
    yield


@pytest.fixture()
def redispatch_mem_db(monkeypatch):
    import sqlite3
    import threading
    from src.domains.runtime.engine import service as svc

    import src.domains.mgmt.user.org_db
    from src.domains.runtime.pipeline import event_pipeline
    import src.api.session_store
    from src.domains.mgmt.user import db as _udb

    test_db = sqlite3.connect(":memory:", check_same_thread=False)
    test_db.execute("PRAGMA foreign_keys=OFF")
    test_db.executescript("""
    CREATE TABLE agent_tasks (
        id TEXT PRIMARY KEY, agent_session_id TEXT DEFAULT '', runtime_id INTEGER DEFAULT 0,
        event_seq INTEGER, issue_id TEXT DEFAULT '', repo_key TEXT DEFAULT '',
        agent_type TEXT DEFAULT '', skill TEXT DEFAULT '', skill_id INTEGER DEFAULT 0,
        prompt TEXT DEFAULT '', cwd TEXT DEFAULT '', runtime_session_id TEXT DEFAULT '',
        event_type TEXT DEFAULT '', account TEXT DEFAULT '', user_id INTEGER DEFAULT 0,
        repo_gitcode_token TEXT DEFAULT '', env_extra TEXT DEFAULT '{}',
        skill_files TEXT DEFAULT '{}', server_url TEXT DEFAULT '',
        issue_session_id TEXT DEFAULT '',
        project_info_files TEXT DEFAULT '{}', project_info_meta TEXT DEFAULT '{}',
        knowledge_files TEXT DEFAULT '{}', project_info_file_urls TEXT DEFAULT '{}',
        knowledge_file_urls TEXT DEFAULT '{}', attempts INTEGER DEFAULT 0,
        pool_agent_type TEXT DEFAULT '', affinity_runtime_id INTEGER DEFAULT 0,
        pool_tag TEXT DEFAULT '', pool_engine_ids TEXT DEFAULT '',
        status TEXT DEFAULT 'queued', stream_ended INTEGER DEFAULT 0, self_reported INTEGER DEFAULT 0,
        exit_code INTEGER, result_text TEXT DEFAULT '', errors TEXT DEFAULT '', stderr TEXT DEFAULT '',
        usage_json TEXT DEFAULT '{}', started_at TEXT, completed_at TEXT, created_at TEXT,
        user_gitcode_token TEXT DEFAULT ''
    );
    CREATE TABLE agent_runtimes (
        id INTEGER PRIMARY KEY, name TEXT, status TEXT DEFAULT 'offline',
        healthy INTEGER DEFAULT 0, installed INTEGER DEFAULT 0, credential_id INTEGER DEFAULT 0,
        last_seen_at TEXT, scope TEXT DEFAULT '', busy_slots INTEGER DEFAULT 0,
        max_concurrent INTEGER DEFAULT 4, probe_status TEXT DEFAULT ''
    );
    CREATE TABLE runtime_credentials (
        id INTEGER PRIMARY KEY, scope TEXT DEFAULT 'global', owner_id TEXT DEFAULT '',
        owner_name TEXT DEFAULT '', device_name TEXT DEFAULT '', status TEXT DEFAULT 'active',
        provider TEXT DEFAULT '', runtime_type TEXT DEFAULT 'local', runtime_info TEXT DEFAULT '',
        engine_uid VARCHAR(36) DEFAULT NULL
    );
    CREATE TABLE engine_capabilities (
        runtime_id INTEGER, tag TEXT, max_concurrent INTEGER DEFAULT 4, enabled INTEGER DEFAULT 1
    );
    CREATE TABLE events (
        seq INTEGER PRIMARY KEY, repo_key TEXT, event_type TEXT, source TEXT, issue_id TEXT,
        title TEXT, summary TEXT, actor TEXT, payload TEXT DEFAULT '', agent_type TEXT,
        runtime TEXT, skill TEXT, status TEXT, exit_code INTEGER, duration REAL,
        agent_logs TEXT, result TEXT, structured_output TEXT,
        created_at TEXT, started_at TEXT, completed_at TEXT, entity_type TEXT DEFAULT '',
        scene_id TEXT DEFAULT '', org_id INTEGER DEFAULT 0, idempotency_key TEXT DEFAULT ''
    );
    CREATE TABLE devops_agent_session (
        repo_key TEXT, agent_type TEXT, runtime_id INTEGER DEFAULT 0
    );
    CREATE TABLE event_active_guard (
        repo_key TEXT, issue_id TEXT, agent_type TEXT, seq INTEGER, created_at TEXT
    );
    """)
    _lock = threading.RLock()
    import src.kernel.session_manager as _sm
    import src.domains.runtime.event_store as _es
    monkeypatch.setattr(_sm, "db", test_db, raising=False)
    monkeypatch.setattr(_sm, "db_lock", _lock, raising=False)
    monkeypatch.setattr(_es, "db", test_db, raising=False)
    monkeypatch.setattr(_es, "db_lock", _lock, raising=False)
    monkeypatch.setattr(svc, "db", test_db, raising=False)
    monkeypatch.setattr(svc, "db_lock", _lock, raising=False)
    yield test_db
    test_db.close()


from src.domains.mgmt.plugin_market.schema import PLATFORM_ENGINES as _PLUGIN_SIX_ENGINES
from src.domains.mgmt.plugin_market.validator import ProbeResult


def build_cli_manifest():
    return {
        "name": "demo-weather-cli",
        "version": "1.0.0",
        "adapters": [
            {
                "id": "default",
                "transport": "cli",
                "command": "demo-weather",
                "compat": {"engines": list(_PLUGIN_SIX_ENGINES)},
            }
        ],
        "commands": [
            {
                "name": "weather.query",
                "adapters": ["default"],
                "params": [{"name": "city", "type": "string", "required": True}],
            }
        ],
        "permissions": {"exec": ["demo-weather"]},
    }


@pytest.fixture
def cli_manifest_factory():
    return build_cli_manifest


def _probe_stub(status, evidence="stub"):
    def _prober(command, adapter):
        return ProbeResult(status=status, evidence=evidence)
    return _prober


@pytest.fixture
def probe_ok():
    return _probe_stub("ok")


@pytest.fixture
def probe_auth_required():
    return _probe_stub("auth_required", evidence="HTTP 401")


@pytest.fixture
def probe_invalid():
    return _probe_stub("invalid")


@pytest.fixture(autouse=False)
def plugin_market_stubs(request, monkeypatch, cli_manifest_factory, probe_ok,
                        probe_auth_required, probe_invalid):
    """把共享工厂/桩绑定为用例实例属性，供插件市场测试文件以 self._* 引用。

    服务端探测白名单默认放开工厂命令（demo-weather/demo-mcp），仅探测执行路径读取，
    用例可再用 monkeypatch.setenv 覆盖以验证白名单收缩语义。
    """
    monkeypatch.setenv("PLUGIN_MARKET_PROBE_EXEC_WHITELIST", "demo-weather,demo-mcp")
    inst = request.instance
    if inst is not None:
        inst._manifest_factory = cli_manifest_factory
        inst._probe_ok = probe_ok
        inst._probe_auth_required = probe_auth_required
        inst._probe_invalid = probe_invalid


@pytest.fixture(autouse=True)
def _reset_repo_bot_token_cache():
    try:
        from src.kernel.token_resolver import _fallback_warn_at, invalidate_repo_bot_token_cache

        invalidate_repo_bot_token_cache()
        _fallback_warn_at.clear()
    except Exception:
        pass
    yield
    try:
        from src.kernel.token_resolver import _fallback_warn_at, invalidate_repo_bot_token_cache

        invalidate_repo_bot_token_cache()
        _fallback_warn_at.clear()
    except Exception:
        pass


@pytest.fixture(autouse=True)
def _reset_git_credential_cache():
    try:
        from src.domains.mgmt import git_credential_cache

        git_credential_cache.reset()
    except Exception:
        pass
    yield
    try:
        from src.domains.mgmt import git_credential_cache

        git_credential_cache.reset()
    except Exception:
        pass
