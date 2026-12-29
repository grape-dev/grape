import json
import sys

import pytest

from src.domains.runtime.engine import engine_model
from src.domains.runtime.engine.provider_check import validate_engine_llm_provider


SECRET = "sk-issue-8485-secret"
OTHER_SECRET = "sk-unrelated-secret"
KEY_ENV = "HERMES_CUSTOM_TEST_API_KEY"


@pytest.fixture(autouse=True)
def _windows_for_dotenv_tests(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")


def _write_config(home, body):
    (home / "config.yaml").write_text(body, encoding="utf-8")


def _write_dotenv(home, body):
    (home / ".env").write_text(body, encoding="utf-8")


def test_read_hermes_model_config_uses_dotenv_key_for_key_env(tmp_path):
    _write_config(tmp_path, f"""
model:
  default: deepseek-test-model
  provider: opengw
  base_url: https://gateway.example.test/v1
providers:
  opengw:
    key_env: {KEY_ENV}
""")
    _write_dotenv(tmp_path, f'{KEY_ENV}="{SECRET}"\nOTHER_UNUSED_KEY={OTHER_SECRET}\n')

    cfg = engine_model.read_hermes_model_config(str(tmp_path), env={})

    assert cfg["default_model"] == "deepseek-test-model"
    assert cfg["targets"] == [
        {"base_url": "https://gateway.example.test/v1", "api_key": SECRET,
         "models": ["deepseek-test-model"]},
    ]
    assert cfg["warnings"] == []


def test_dotenv_only_loads_referenced_names(tmp_path):
    _write_config(tmp_path, f"""
model:
  default: deepseek-test-model
  provider: opengw
  base_url: https://gateway.example.test/v1
providers:
  opengw:
    key_env: {KEY_ENV}
""")
    _write_dotenv(tmp_path, f'export {KEY_ENV}="{SECRET}" # comment\nOTHER_UNUSED_KEY={OTHER_SECRET}\n')

    values = engine_model._read_hermes_dotenv(str(tmp_path), [KEY_ENV])

    assert values == {KEY_ENV: SECRET}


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


def test_worker_env_overrides_dotenv_without_mutating_caller_env(tmp_path):
    _write_config(tmp_path, f"""
model:
  default: deepseek-test-model
  provider: opengw
  base_url: https://gateway.example.test/v1
providers:
  opengw:
    key_env: {KEY_ENV}
""")
    _write_dotenv(tmp_path, f"{KEY_ENV}={SECRET}\n")
    caller_env = {KEY_ENV: "sk-from-worker-env"}

    cfg = engine_model.read_hermes_model_config(str(tmp_path), env=caller_env)

    assert cfg["targets"][0]["api_key"] == "sk-from-worker-env"
    assert caller_env == {KEY_ENV: "sk-from-worker-env"}


def test_dotenv_key_does_not_leak_to_os_environ_or_provider_reason(tmp_path, monkeypatch):
    monkeypatch.delenv(KEY_ENV, raising=False)
    _write_config(tmp_path, f"""
model:
  default: deepseek-test-model
  provider: opengw
  base_url: https://gateway.example.test/v1
providers:
  opengw:
    key_env: {KEY_ENV}
""")
    _write_dotenv(tmp_path, f"{KEY_ENV}={SECRET}\n")

    state = validate_engine_llm_provider("hermes", env={"HERMES_HOME": str(tmp_path)})

    assert state["ok"] is True
    assert state["provider"] == "https://gateway.example.test/v1"
    assert SECRET not in state["reason"]
    assert SECRET not in json.dumps(state)
    assert KEY_ENV not in __import__("os").environ


def test_missing_dotenv_keeps_existing_unresolved_warning(tmp_path):
    _write_config(tmp_path, f"""
model:
  default: deepseek-test-model
  provider: opengw
  base_url: https://gateway.example.test/v1
providers:
  opengw:
    key_env: {KEY_ENV}
""")

    cfg = engine_model.read_hermes_model_config(str(tmp_path), env={})

    assert cfg["targets"] == []
    assert any("has no resolvable api_key" in w for w in cfg["warnings"])
    assert SECRET not in json.dumps(cfg)


def test_linux_does_not_load_dotenv_for_now(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    _write_config(tmp_path, f"""
model:
  default: deepseek-test-model
  provider: opengw
  base_url: https://gateway.example.test/v1
providers:
  opengw:
    key_env: {KEY_ENV}
""")
    _write_dotenv(tmp_path, f"{KEY_ENV}={SECRET}\n")

    cfg = engine_model.read_hermes_model_config(str(tmp_path), env={})

    assert cfg["targets"] == []
    assert any("has no resolvable api_key" in w for w in cfg["warnings"])
    assert SECRET not in json.dumps(cfg)


def test_dotenv_file_that_is_directory_or_unreadable_is_ignored(tmp_path):
    _write_config(tmp_path, f"""
model:
  default: deepseek-test-model
  provider: opengw
  base_url: https://gateway.example.test/v1
providers:
  opengw:
    key_env: {KEY_ENV}
""")
    (tmp_path / ".env").mkdir()

    cfg = engine_model.read_hermes_model_config(str(tmp_path), env={})

    assert cfg["targets"] == []
    assert any("has no resolvable api_key" in w for w in cfg["warnings"])