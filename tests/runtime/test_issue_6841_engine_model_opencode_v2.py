"""Issue #6841：opencode V2 配置读取兼容（`providers` + `settings` + `{file:...}`）。

公开契约：
  1. `read_opencode_model_config()`：V2 `providers`（复数）优先、V1 `provider` 回退；
     baseURL/apiKey 先取 provider 的 `settings`，再回退 `options`；
  2. `_resolve_opencode_key()`：`{file:path}` 读文件内容（去首尾空白）作密钥，
     相对路径按配置文件目录解析；读取失败降级为 warning，不抛错；
  3. `targets[0]` 仍是 default 模型所在网关（探活最小调用固定打 targets[0]）；
  4. `provider_check.validate_engine_llm_provider()` 在 V2 配置下 `ok=True`。
"""
import json
import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)

from src.domains.runtime.engine import engine_model, provider_check


BASE = "https://llm.baidu-maas.example/v1"


def _write(tmp_path, cfg, name="opencode.json"):
    path = tmp_path / name
    path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    return str(path)


def _v2_cfg(api_key="{env:BAIDU_MAAS_API_KEY}", base_url=BASE):
    return {
        "$schema": "https://opencode.ai/config.json",
        "model": "baidu-maas/qianfan-v4",
        "providers": {
            "baidu-maas": {
                "name": "Baidu MaaS",
                "package": "@opencode/ai/providers/openai-compatible",
                "settings": {"baseURL": base_url, "apiKey": api_key},
                "models": {"qianfan-v4": {"name": "Qianfan v4"}},
            }
        },
    }


def _env():
    return {"BAIDU_MAAS_API_KEY": "sk-v2-6841"}


class TestOpencodeV2Providers:
    def test_targets_extracted_from_settings(self, tmp_path):
        cfg = engine_model.read_opencode_model_config(_write(tmp_path, _v2_cfg()), env=_env())
        assert cfg["default_model"] == "qianfan-v4"            # provider 前缀已剥离
        assert cfg["targets"], cfg["warnings"]
        target = cfg["targets"][0]
        assert target["base_url"] == BASE
        assert target["api_key"] == "sk-v2-6841"
        assert "qianfan-v4" in target["models"]
        assert not any("not found" in w for w in cfg["warnings"])

    def test_provider_check_ok(self, tmp_path):
        path = _write(tmp_path, _v2_cfg())
        out = provider_check.validate_engine_llm_provider("opencode", config_path=path, env=_env())
        assert out["ok"] is True, out
        assert out["provider"] == BASE

    def test_default_gateway_ordered_first(self, tmp_path):
        cfg = _v2_cfg()
        cfg["providers"]["other"] = {
            "settings": {"baseURL": "https://other.example/v1", "apiKey": "k2"},
            "models": {"m1": {}},
        }
        parsed = engine_model.read_opencode_model_config(_write(tmp_path, cfg), env=_env())
        assert parsed["targets"][0]["base_url"] == BASE

    def test_v2_providers_preferred_over_v1_provider(self, tmp_path):
        cfg = _v2_cfg()
        cfg["provider"] = {
            "legacy": {"options": {"baseURL": "https://v1.example/v1", "apiKey": "k1"},
                       "models": {"m1": {}}},
        }
        parsed = engine_model.read_opencode_model_config(_write(tmp_path, cfg), env=_env())
        urls = [t["base_url"] for t in parsed["targets"]]
        assert urls == [BASE], urls


class TestOpencodeV2KeyFileRef:
    def test_absolute_path_resolved_and_trimmed(self, tmp_path):
        key_file = tmp_path / "maas.key"
        key_file.write_text("  sk-from-file\n", encoding="utf-8")
        cfg = engine_model.read_opencode_model_config(
            _write(tmp_path, _v2_cfg(api_key="{file:%s}" % key_file)), env={})
        assert cfg["targets"][0]["api_key"] == "sk-from-file"

    def test_home_relative_and_config_relative_paths(self, tmp_path, monkeypatch):
        home = tmp_path / "home"
        (home / ".secrets").mkdir(parents=True)
        (home / ".secrets" / "maas.key").write_text("sk-home\n", encoding="utf-8")
        (tmp_path / "local.key").write_text("sk-local\n", encoding="utf-8")
        monkeypatch.setenv("HOME", str(home))

        by_home = engine_model.read_opencode_model_config(
            _write(tmp_path, _v2_cfg(api_key="{file:~/.secrets/maas.key}"),
                   name="home.json"), env={})
        assert by_home["targets"][0]["api_key"] == "sk-home"

        by_dir = engine_model.read_opencode_model_config(
            _write(tmp_path, _v2_cfg(api_key="{file:local.key}"), name="dir.json"), env={})
        assert by_dir["targets"][0]["api_key"] == "sk-local"

    def test_missing_file_degrades_to_warning(self, tmp_path):
        cfg = engine_model.read_opencode_model_config(
            _write(tmp_path, _v2_cfg(api_key="{file:%s}" % (tmp_path / "absent.key"))), env={})
        assert cfg["targets"] == []
        assert any("absent.key" in w for w in cfg["warnings"]), cfg["warnings"]


class TestOpencodeV1Regression:
    def test_v1_only_config_still_parsed(self, tmp_path):
        cfg = {
            "model": "custom/deepseek-v4-flash",
            "provider": {
                "custom": {
                    "options": {"baseURL": BASE, "apiKey": "{env:BAIDU_MAAS_API_KEY}"},
                    "models": {"deepseek-v4-flash": {}},
                }
            },
        }
        parsed = engine_model.read_opencode_model_config(_write(tmp_path, cfg), env=_env())
        assert parsed["default_model"] == "deepseek-v4-flash"
        assert parsed["targets"][0]["base_url"] == BASE
        assert parsed["targets"][0]["api_key"] == "sk-v2-6841"