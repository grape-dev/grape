"""Issue #6021：provider_check 对云沙箱/provider-managed 引擎放行 unverified。

锁定验收：
- cloud worker（本机无 key env、config 网关存在但无 key）：放行 unverified，不再误杀；
- 本地 direct 引擎（同类 config、无任何 env key）：仍拒绝，不回退 #4346；
- config 中 `key_env` 指名的自定义环境变量已提供时，视为「env 提供」；
- agent.py 注册循环把引擎 runtime_type 传给校验入口。
"""
import sys

from src.domains.runtime.engine import provider_check


def _write_hermes_config(tmp_path, monkeypatch, body):
    home = tmp_path / "hermes-home"
    home.mkdir()
    (home / "config.yaml").write_text(body, encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    return home


def test_cloud_runtime_without_local_key_passes_unverified(tmp_path, monkeypatch):
    _write_hermes_config(tmp_path, monkeypatch, (
        "model:\n"
        "  default: glm-5.3\n"
        "  base_url: https://gw.example.com/v1\n"
    ))
    res = provider_check.validate_engine_llm_provider(
        "hermes-cred-cloud", env={}, runtime_type="cloud")
    assert res["ok"] is True
    assert res["source"] == "unverified"
    assert "runtime_type=cloud" in res["reason"]


def test_local_direct_runtime_without_config_still_rejected(tmp_path, monkeypatch):
    _write_hermes_config(tmp_path, monkeypatch, (
        "model:\n"
        "  default: glm-5.3\n"
        "  base_url: https://gw.example.com/v1\n"
    ))
    res = provider_check.validate_engine_llm_provider(
        "hermes-cred-local", env={}, runtime_type="local")
    assert res["ok"] is False, res
    assert "not usable" in res["reason"]


def test_key_env_custom_name_present_counts_as_env_provided(tmp_path, monkeypatch):
    _write_hermes_config(tmp_path, monkeypatch, (
        "model:\n"
        "  default: glm-5.3\n"
        "  base_url: https://gw.example.com/v1\n"
        "  key_env: HERMES_CUSTOM_CLOUD_6021_KEY\n"
    ))
    env = {"HERMES_CUSTOM_CLOUD_6021_KEY": "sk-cloud"}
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
    """#6021 卫生收口：registration_state 末行本地兜底透传 runtime_type。

    该分支生产不可达（apply_registration_state 对缺上报 worker fail-open），
    但若未来被起用，托管引擎必须走 unverified 放行而非本地配置误杀——
    本用例钉住透传不回退。
    """
    _write_hermes_config(tmp_path, monkeypatch, (
        "model:\n"
        "  default: glm-5.3\n"
        "  base_url: https://gw.example.com/v1\n"
    ))
    res = provider_check.registration_state(
        "hermes", reported=None, env={}, runtime_type="cloud")
    assert res["ok"] is True
    assert res["source"] == "unverified"
    # 对照：同 config 走 local 仍拒绝（不因透传放宽 local 口径）
    res_local = provider_check.registration_state(
        "hermes", reported=None, env={}, runtime_type="local")
    assert res_local["ok"] is False
