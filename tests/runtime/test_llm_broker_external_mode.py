import os
import subprocess
import sys

import pytest

from src.domains.runtime.agents.sandbox import llm_broker as lb


def test_broker_mode_default_and_variants(monkeypatch):
    monkeypatch.delenv("GRAPE_LLM_BROKER_MODE", raising=False)
    assert lb.broker_mode() == "embedded"
    monkeypatch.setenv("GRAPE_LLM_BROKER_MODE", "external")
    assert lb.broker_mode() == "external"
    monkeypatch.setenv("GRAPE_LLM_BROKER_MODE", "junk")
    assert lb.broker_mode() == "embedded", "坏值回默认，不猜"


def test_target_base_external_uses_url(monkeypatch):
    monkeypatch.setenv("GRAPE_LLM_BROKER_MODE", "external")
    monkeypatch.setenv("GRAPE_LLM_BROKER_URL", "http://127.0.0.1:8085/")
    assert lb.broker_target_base("https://g.example.com") == "http://127.0.0.1:8085/"


def test_target_base_external_missing_url_is_empty_not_fallback(monkeypatch):
    monkeypatch.setenv("GRAPE_LLM_BROKER_MODE", "external")
    monkeypatch.delenv("GRAPE_LLM_BROKER_URL", raising=False)
    assert lb.broker_target_base("https://g.example.com") == ""


def test_target_base_embedded_uses_server_url(monkeypatch):
    monkeypatch.setenv("GRAPE_LLM_BROKER_MODE", "embedded")
    assert lb.broker_target_base("https://g.example.com") == "https://g.example.com"


def test_server_side_swap_points_at_external_url(monkeypatch):
    from src.domains.runtime.routes import runtime as rt
    from src.domains.runtime import llm_broker_settings as lbs
    from src.domains.runtime import llm_broker_nodes as nodes

    monkeypatch.setattr(nodes, "has_ready_node", lambda: True)
    monkeypatch.setenv("GRAPE_LLM_BROKER", "on")
    monkeypatch.setenv("GRAPE_LLM_TOKEN_SECRET", "unit-secret")
    monkeypatch.setenv("GRAPE_LLM_BROKER_MODE", "embedded")
    lbs.ensure_table()
    lbs.update_settings("external", "http://127.0.0.1:8085", "test")
    rows = {}

    def _upsert(row_id, task_id, token_hash, backend_name, expires_at):
        rows[token_hash] = (task_id, backend_name, expires_at)

    import src.domains.mgmt.public as mg
    monkeypatch.setattr(mg, "upsert_task_proxy_token", _upsert)
    monkeypatch.setattr(mg, "task_proxy_token_row", lambda h: rows.get(h))
    monkeypatch.setattr(mg, "purge_task_proxy_tokens", lambda t: 1)
    env = {"_LLM_API_KEY": "sk-REAL", "_LLM_BASE_URL": "https://api.deepseek.com/v1",
           "GRAPE_SERVER_URL": "https://g.example.com"}
    try:
        assert rt._apply_broker_token_server_side(env, "task-X1", "hermes") is True
        assert env["_LLM_BASE_URL"] == "https://g.example.com/llm-gw/api/llm-proxy/t1/task-X1/v1"

        env2 = {"_LLM_API_KEY": "sk-REAL", "_LLM_BASE_URL": "https://api.deepseek.com/v1"}
        assert rt._apply_broker_token_server_side(env2, "task-X2", "hermes") is True
        assert env2["_LLM_BASE_URL"] == "http://127.0.0.1:8085/llm-gw/api/llm-proxy/t1/task-X2/v1"
    finally:
        lbs.update_settings("embedded", "", "test-cleanup")


def test_server_side_swap_external_missing_url_fails_closed(monkeypatch):
    from src.domains.runtime.routes import runtime as rt
    monkeypatch.setenv("GRAPE_LLM_BROKER", "on")
    monkeypatch.setenv("GRAPE_LLM_BROKER_MODE", "external")
    monkeypatch.delenv("GRAPE_LLM_BROKER_URL", raising=False)
    monkeypatch.delenv("GRAPE_SERVER_URL", raising=False)
    env = {"_LLM_API_KEY": "sk-REAL"}
    assert rt._apply_broker_token_server_side(env, "task-X2", "hermes") is False


def test_broker_run_script_builds_app():
    repo_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    script = os.path.join(repo_root, "scripts", "grape-broker-run.py")
    out = subprocess.run(
        [sys.executable, "-c",
         "import sys, importlib.util; sys.path.insert(0, %r); "
         "spec = importlib.util.spec_from_file_location('grape_broker_run', %r); "
         "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m); "
         "app = m.build_app(); "
         "from src.domains.runtime.routes import llm_proxy as _lp; "
         "assert any(r is _lp.router or getattr(r, 'path', '') == '/healthz' for r in app.routes); "
         "assert any(getattr(r, 'path', '') == '/healthz' for r in app.routes); "
         "print('APP_OK')" % (repo_root, script)],
        capture_output=True, text=True, timeout=120)
    assert "APP_OK" in out.stdout, out.stderr[-400:]


def test_broker_run_script_requires_node_credentials():
    repo_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    env = {k: v for k, v in os.environ.items()
           if k not in ("GRAPE_BROKER_NODE_ID", "GRAPE_BROKER_NODE_SECRET",
                        "GRAPE_BROKER_NODE_FINGERPRINT")}
    out = subprocess.run(
        [sys.executable, os.path.join(repo_root, "scripts", "grape-broker-run.py")],
        capture_output=True, text=True, timeout=60, env=env)
    assert out.returncode == 2, (out.returncode, out.stderr[-200:])
    assert "GRAPE_BROKER_NODE_ID" in out.stderr


def test_broker_run_script_node_credential_guard(monkeypatch):
    import importlib.util

    repo_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    spec = importlib.util.spec_from_file_location(
        "grape_broker_run_node_test", os.path.join(repo_root, "scripts", "grape-broker-run.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    monkeypatch.delenv("GRAPE_BROKER_NODE_ID", raising=False)
    monkeypatch.delenv("GRAPE_BROKER_NODE_SECRET", raising=False)
    assert "GRAPE_BROKER_NODE_ID" in mod._node_credential_config_error()

    monkeypatch.setenv("GRAPE_BROKER_NODE_ID", "node-x")
    assert "GRAPE_BROKER_NODE_SECRET" in mod._node_credential_config_error()
    monkeypatch.setenv("GRAPE_BROKER_NODE_SECRET", "s" * 40)
    assert mod._node_credential_config_error() == ""



def test_off_mode_keeps_real_key_direct(monkeypatch):
    import src.domains.runtime.llm_broker_settings as lbs
    import src.domains.runtime.routes.runtime as rt

    monkeypatch.setenv("GRAPE_LLM_BROKER", "on")
    monkeypatch.setattr(lbs, "get_settings", lambda *a, **k: {"mode": "off", "broker_url": ""})
    env = {"_LLM_API_KEY": "sk-real-key", "_LLM_BASE_URL": "https://upstream.example/v1",
           "GRAPE_SERVER_URL": "http://127.0.0.1:8090"}
    assert rt._apply_broker_token_server_side(env, "task-OFF", "hermes") is True, \
        "直连形态 env 必须可下发（False 会被上游判成票据签发失败）"
    assert env["_LLM_API_KEY"] == "sk-real-key", "off 不得改写 key"
    assert env["_LLM_BASE_URL"] == "https://upstream.example/v1", "off 不得改写 base"
    assert "GRAPE_LLM_BROKER_ENABLED" not in env


def test_broker_run_forces_dataplane_role_and_external_mode(monkeypatch):
    import importlib.util
    import sys
    import types

    repo_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    spec = importlib.util.spec_from_file_location(
        "grape_broker_run_force_test",
        os.path.join(repo_root, "scripts", "grape-broker-run.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    monkeypatch.setenv("GRAPE_BROKER_NODE_ID", "node-x")
    monkeypatch.setenv("GRAPE_BROKER_NODE_SECRET", "s" * 40)
    monkeypatch.setenv("GRAPE_LLM_BROKER_MODE", "embedded")
    monkeypatch.setenv("GRAPE_LLM_BROKER_DATAPLANE", "0")
    monkeypatch.setattr(mod, "build_app", lambda: object())
    ran = {}
    stub = types.SimpleNamespace(run=lambda app, host, port, log_level: ran.update(
        app=app, host=host, port=port))
    monkeypatch.setitem(sys.modules, "uvicorn", stub)
    monkeypatch.setenv("GRAPE_LLM_BROKER_CONTROL_URL", "http://127.0.0.1:38083")
    assert mod.main() == 0
    assert os.environ["GRAPE_LLM_BROKER_DATAPLANE"] == "1"
    assert os.environ["GRAPE_LLM_BROKER_MODE"] == "external"
    assert ran["host"] == "127.0.0.1" and ran["port"] == 8085
