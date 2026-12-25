import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

import src.domains.runtime.engine.local_probe as local_probe
import src.domains.runtime.engine.engine_model as engine_model
from src.domains.runtime.engine import acp_bootstrap


def _hermes_engine():
    return {"name": "hermes", "cli_path": sys.executable, "installed": True}


def _patch_acp_ok(monkeypatch):
    monkeypatch.setattr(acp_bootstrap, "_acp_check", lambda cli, timeout=None: True)


class TestHermesModelCallProbe:
    def test_model_not_found_marks_unhealthy_with_reason(self, monkeypatch):
        _patch_acp_ok(monkeypatch)
        monkeypatch.setattr(engine_model, "read_hermes_model_config", lambda home=None: {
            "config_path": "/tmp/x/config.yaml", "default_model": "deepseek-v4-flash-0731",
            "targets": [{"base_url": "https://gw/v1", "api_key": "sk-k",
                         "models": ["deepseek-v4-flash-0731"]}], "warnings": []})
        monkeypatch.setattr(
            engine_model, "minimal_model_call",
            lambda cfg, timeout=None, post=None: (False, {"model_call": "model_not_found: deepseek-v4-flash-0731"}))
        out = local_probe.probe_local_engines([_hermes_engine()])[0]
        assert out["healthy"] is False
        assert out["probe_detail"]["model_call"] == "model_not_found: deepseek-v4-flash-0731"

    def test_model_call_ok_keeps_healthy(self, monkeypatch):
        _patch_acp_ok(monkeypatch)
        monkeypatch.setattr(engine_model, "read_hermes_model_config",
                            lambda home=None: None)
        monkeypatch.setattr(
            engine_model, "minimal_model_call",
            lambda cfg, timeout=None, post=None: (True, {"model_call": "ok", "model": "glm-5.3"}))
        out = local_probe.probe_local_engines([_hermes_engine()])[0]
        assert out["healthy"] is True
        assert "model_not_found" not in str(out.get("probe_detail", {}))

    def test_network_unreachable_not_misjudged(self, monkeypatch):
        _patch_acp_ok(monkeypatch)
        monkeypatch.setattr(engine_model, "read_hermes_model_config", lambda home=None: {
            "config_path": "/tmp/x/config.yaml", "default_model": "glm-5.3",
            "targets": [{"base_url": "https://gw/v1", "api_key": "sk-k", "models": ["glm-5.3"]}],
            "warnings": []})
        monkeypatch.setattr(
            engine_model, "minimal_model_call",
            lambda cfg, timeout=None, post=None: (True, {"model_call": "skipped: network unreachable"}))
        out = local_probe.probe_local_engines([_hermes_engine()])[0]
        assert out["healthy"] is True
        assert "skipped" in out["probe_detail"]["model_call"]

    def test_failed_hermes_does_not_affect_other_engines(self, monkeypatch):
        _patch_acp_ok(monkeypatch)
        monkeypatch.setattr(engine_model, "read_hermes_model_config", lambda home=None: {
            "config_path": "/tmp/x/config.yaml", "default_model": "m",
            "targets": [{"base_url": "https://gw/v1", "api_key": "k", "models": ["m"]}],
            "warnings": []})
        monkeypatch.setattr(
            engine_model, "minimal_model_call",
            lambda cfg, timeout=None, post=None: (False, {"model_call": "model_not_found: m"}))
        others = [
            {"name": "probe-ok-1", "cli_path": sys.executable, "installed": True},
            {"name": "probe-ok-2", "cli_path": sys.executable, "installed": True},
        ]
        out = local_probe.probe_local_engines([_hermes_engine(), *others])
        by_name = {r["name"]: r for r in out}
        assert by_name["hermes"]["healthy"] is False
        assert by_name["probe-ok-1"]["healthy"] is True
        assert by_name["probe-ok-2"]["healthy"] is True

    def test_acp_fail_short_circuits_without_model_call(self, monkeypatch):
        monkeypatch.setattr(acp_bootstrap, "_acp_check", lambda cli: False)
        called = {"n": 0}

        def _should_not_call(cfg, timeout=None, post=None):
            called["n"] += 1
            return True, {}
        monkeypatch.setattr(engine_model, "read_hermes_model_config", lambda home=None: None)
        monkeypatch.setattr(engine_model, "minimal_model_call", _should_not_call)
        out = local_probe.probe_local_engines([_hermes_engine()])[0]
        assert out["healthy"] is False
        assert called["n"] == 0

    def test_model_call_url_normalized_when_base_url_has_no_v1(self, monkeypatch):
        _patch_acp_ok(monkeypatch)
        monkeypatch.setattr(engine_model, "read_hermes_model_config", lambda home=None: {
            "config_path": "/tmp/x/config.yaml", "default_model": "glm-5.3",
            "targets": [{"base_url": "https://gw", "api_key": "sk-k",
                         "models": ["glm-5.3"]}], "warnings": []})
        seen = {}

        def _fetch(url, api_key, timeout, method="GET", body=None):
            seen["url"] = url
            if url == "https://gw/v1/chat/completions":
                return 200, '{"choices":[{"message":{}}]}'
            return 404, '{"error":"Model not found"}'

        monkeypatch.setattr(engine_model, "_default_fetch", _fetch)
        out = local_probe.probe_local_engines([_hermes_engine()])[0]
        assert seen["url"] == "https://gw/v1/chat/completions"
        assert out["healthy"] is True, "base_url 无 /v1 的探活不得被误判为不健康"
