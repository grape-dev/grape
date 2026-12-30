import json
import os
import sys

from src.domains.runtime.engine import engine_model
from src.domains.runtime.engine.provider_check import validate_engine_llm_provider


SECRET = "sk-issue-8485-secret"
OTHER_SECRET = "sk-unrelated-secret"
KEY_ENV = "HERMES_CUSTOM_TEST_API_KEY"


def _write_config(home, body):
    (home / "config.yaml").write_text(body, encoding="utf-8")


def _write_provider_config(home, provider_body):
    _write_config(home, f"""
model:
  default: deepseek-test-model
  provider: opengw
  base_url: https://gateway.example.test/v1
providers:
  opengw:
{provider_body}""")


def _write_dotenv(home, body):
    (home / ".env").write_text(body, encoding="utf-8")


def test_read_hermes_model_config_uses_dotenv_key_for_key_env(tmp_path):
    _write_provider_config(tmp_path, f"    key_env: {KEY_ENV}\n")
    _write_dotenv(tmp_path, f'{KEY_ENV}="{SECRET}"\nOTHER_UNUSED_KEY={OTHER_SECRET}\n')

    cfg = engine_model.read_hermes_model_config(str(tmp_path), env={})

    assert cfg["default_model"] == "deepseek-test-model"
    assert cfg["targets"] == [
        {"base_url": "https://gateway.example.test/v1", "api_key": SECRET,
         "models": ["deepseek-test-model"]},
    ]
    assert cfg["warnings"] == []


def test_read_hermes_model_config_resolves_api_key_placeholder_from_dotenv(tmp_path):
    _write_config(tmp_path, """
model:
  default: deepseek-test-model
  base_url: https://gateway.example.test/v1
  api_key: ${CUSTOM_API_KEY}
""")
    _write_dotenv(tmp_path, f"CUSTOM_API_KEY={SECRET}\n")

    cfg = engine_model.read_hermes_model_config(str(tmp_path), env={})

    assert cfg["targets"][0]["api_key"] == SECRET


def test_provider_api_key_env_resolves_from_dotenv(tmp_path):
    _write_provider_config(tmp_path, f"    api_key_env: {KEY_ENV}\n")
    _write_dotenv(tmp_path, f"{KEY_ENV}={SECRET}\n")

    cfg = engine_model.read_hermes_model_config(str(tmp_path), env={})

    assert cfg["targets"][0]["api_key"] == SECRET


def test_worker_env_overrides_dotenv_without_mutating_caller_env(tmp_path):
    _write_provider_config(tmp_path, f"    key_env: {KEY_ENV}\n")
    _write_dotenv(tmp_path, f"{KEY_ENV}={SECRET}\n")
    caller_env = {KEY_ENV: "sk-from-worker-env"}

    cfg = engine_model.read_hermes_model_config(str(tmp_path), env=caller_env)

    assert cfg["targets"][0]["api_key"] == "sk-from-worker-env"
    assert caller_env == {KEY_ENV: "sk-from-worker-env"}


def test_dotenv_only_referenced_names_and_secret_not_leaked(tmp_path, monkeypatch):
    monkeypatch.delenv(KEY_ENV, raising=False)
    _write_provider_config(tmp_path, f"    key_env: {KEY_ENV}\n")
    _write_dotenv(tmp_path, f'export {KEY_ENV}="{SECRET}" # comment\nOTHER_UNUSED_KEY={OTHER_SECRET}\n')

    cfg = engine_model.read_hermes_model_config(str(tmp_path), env={})

    assert cfg["targets"][0]["api_key"] == SECRET
    assert cfg["key_env_names"] == [KEY_ENV]
    assert OTHER_SECRET not in json.dumps(cfg)

    state = validate_engine_llm_provider("hermes", env={"HERMES_HOME": str(tmp_path)})

    assert state["ok"] is True
    assert state["provider"] == "https://gateway.example.test/v1"
    assert SECRET not in state["reason"]
    assert SECRET not in json.dumps(state)
    assert KEY_ENV not in os.environ


def test_missing_dotenv_keeps_existing_unresolved_warning(tmp_path):
    _write_provider_config(tmp_path, f"    key_env: {KEY_ENV}\n")

    cfg = engine_model.read_hermes_model_config(str(tmp_path), env={})

    assert cfg["targets"] == []
    assert any("has no resolvable api_key" in w for w in cfg["warnings"])
    assert not any("cannot read .env" in w for w in cfg["warnings"])
    assert SECRET not in json.dumps(cfg)


def test_unreadable_dotenv_records_warning(tmp_path):
    _write_provider_config(tmp_path, f"    key_env: {KEY_ENV}\n")
    (tmp_path / ".env").mkdir()

    cfg = engine_model.read_hermes_model_config(str(tmp_path), env={})

    assert cfg["targets"] == []
    assert any("cannot read .env" in w for w in cfg["warnings"])
    assert any("has no resolvable api_key" in w for w in cfg["warnings"])


def test_dotenv_bom_is_tolerated(tmp_path):
    _write_provider_config(tmp_path, f"    key_env: {KEY_ENV}\n")
    (tmp_path / ".env").write_bytes(b"\xef\xbb\xbf" + f"{KEY_ENV}={SECRET}\n".encode())

    cfg = engine_model.read_hermes_model_config(str(tmp_path), env={})

    assert cfg["targets"][0]["api_key"] == SECRET


def test_dotenv_unquoted_value_keeps_hash_before_comment(tmp_path):
    _write_provider_config(tmp_path, f"    key_env: {KEY_ENV}\n")
    _write_dotenv(tmp_path, f"{KEY_ENV}=sk-issue-8485#hash # trailing comment\n")

    cfg = engine_model.read_hermes_model_config(str(tmp_path), env={})

    assert cfg["targets"][0]["api_key"] == "sk-issue-8485#hash"


def test_linux_also_loads_dotenv_key_for_key_env(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    _write_provider_config(tmp_path, f"    key_env: {KEY_ENV}\n")
    _write_dotenv(tmp_path, f"{KEY_ENV}={SECRET}\n")

    cfg = engine_model.read_hermes_model_config(str(tmp_path), env={})

    assert cfg["targets"] == [
        {"base_url": "https://gateway.example.test/v1", "api_key": SECRET,
         "models": ["deepseek-test-model"]},
    ]
    assert cfg["warnings"] == []


def test_dotenv_whitespace_value_is_not_treated_as_configured(tmp_path):
    _write_provider_config(tmp_path, f"    key_env: {KEY_ENV}\n")
    _write_dotenv(tmp_path, f'{KEY_ENV}=" "\n')

    cfg = engine_model.read_hermes_model_config(str(tmp_path), env={})

    assert cfg["targets"] == []
    assert any("has no resolvable api_key" in w for w in cfg["warnings"])
    state = validate_engine_llm_provider(
        "hermes", env={"HERMES_HOME": str(tmp_path)}, runtime_type="local")
    assert state["ok"] is False
    assert "not usable" in state["reason"]
