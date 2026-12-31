import sys

from src.domains.runtime.engine import provider_check


def _write_hermes_config(tmp_path, monkeypatch, body):
    home = tmp_path / "hermes-home"
    home.mkdir()
    (home / "config.yaml").write_text(body, encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    return home


def test_cloud_runtime_without_local_key_passes_unverified(tmp_path, monkeypatch):
    home = _write_hermes_config(tmp_path, monkeypatch, (
        "model:\n"
        "  default: glm-5.3\n"
        "  base_url: https://gw.example.com/v1\n"
    ))
    home_env = {"HERMES_HOME": str(home)}
    res = provider_check.validate_engine_llm_provider(
        "hermes-cred-cloud", env=home_env, runtime_type="cloud")
    assert res["ok"] is True
    assert res["source"] == "unverified"
    assert "runtime_type=cloud" in res["reason"]


def test_local_direct_runtime_without_config_still_rejected(tmp_path, monkeypatch):
    home = _write_hermes_config(tmp_path, monkeypatch, (
        "model:\n"
        "  default: glm-5.3\n"
        "  base_url: https://gw.example.com/v1\n"
    ))
    home_env = {"HERMES_HOME": str(home)}
    res = provider_check.validate_engine_llm_provider(
        "hermes-cred-local", env=home_env, runtime_type="local")
    assert res["ok"] is False, res
    assert "not usable" in res["reason"]


def test_key_env_custom_name_present_counts_as_env_provided(tmp_path, monkeypatch):
    home = _write_hermes_config(tmp_path, monkeypatch, (
        "model:\n"
        "  default: glm-5.3\n"
        "  base_url: https://gw.example.com/v1\n"
        "  key_env: HERMES_CUSTOM_CLOUD_6021_KEY\n"
    ))
    env = {
        "HERMES_HOME": str(home),
        "HERMES_CUSTOM_CLOUD_6021_KEY": "sk-cloud",
    }
    res = provider_check.validate_engine_llm_provider(
        "hermes-cred-cloud", env=env, runtime_type="local")
    assert res["ok"] is True, res
    assert res["source"] == "env:HERMES_CUSTOM_CLOUD_6021_KEY"


def test_agent_discovery_passes_cloud_runtime_type(monkeypatch):
    from src.domains.runtime.engine import (
        acp_bootstrap, agent as agent_mod, backend_capability, provider_check,
        registry,
    )

    captured = {}

    def _fake_validate(name, **kw):
        captured.update(kw)
        return {"engine": name, "ok": True, "provider": "", "reason": "",
                "source": "unverified"}

    monkeypatch.setenv("GRAPE_RUNTIME_MODE", "cloud_worker")
    monkeypatch.delenv("CLOUD_WORKER_PROVIDER", raising=False)
    monkeypatch.setattr(registry, "discover_runtimes", lambda: [
        {"name": "hermes", "installed": True, "cli_path": sys.executable}])
    monkeypatch.setattr(acp_bootstrap, "_ensure_hermes_acp", lambda cli: True)
    monkeypatch.setattr(registry, "validate_registration_model",
                        lambda name, **kw: {"engine": name, "status": "skipped",
                                            "message": ""})
    monkeypatch.setattr(backend_capability, "probe_engine_capability",
                        lambda name, cli=None, **kw: {"status": "unknown",
                                                      "reason": "", "engine": name,
                                                      "command": "", "executable": ""})
    monkeypatch.setattr(provider_check, "validate_engine_llm_provider", _fake_validate)

    out = agent_mod._discover_local_runtimes()
    assert out[0]["healthy"] is True
    assert captured.get("runtime_type") == "cloud"


def test_registration_state_fallback_passes_runtime_type(tmp_path, monkeypatch):
    home = _write_hermes_config(tmp_path, monkeypatch, (
        "model:\n"
        "  default: glm-5.3\n"
        "  base_url: https://gw.example.com/v1\n"
    ))
    home_env = {"HERMES_HOME": str(home)}
    res = provider_check.registration_state(
        "hermes", reported=None, env=home_env, runtime_type="cloud")
    assert res["ok"] is True
    assert res["source"] == "unverified"
    res_local = provider_check.registration_state(
        "hermes", reported=None, env=home_env, runtime_type="local")
    assert res_local["ok"] is False
