import pytest

from src.kernel import llm as llm_mod


@pytest.fixture(autouse=True)
def _no_system_credential(monkeypatch):
    monkeypatch.setattr(llm_mod, "_config_from_system_credential", lambda: {})


def test_config_falls_back_to_env_when_hermes_home_has_no_config(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("GRAPE_LLM_BASE_URL", "http://10.2.96.11:8080/v1/")
    monkeypatch.setenv("GRAPE_LLM_MODEL", "intern-llm")
    monkeypatch.setenv("GRAPE_LLM_API_KEY", "sk-probe")
    url, model, key = llm_mod.resolve_llm_endpoint(llm_mod.load_hermes_config(), force_model="")
    assert (url, model, key) == ("http://10.2.96.11:8080/v1", "intern-llm", "sk-probe")


def test_missing_config_names_the_sources_instead_of_the_os_error(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.delenv("GRAPE_LLM_BASE_URL", raising=False)
    with pytest.raises(llm_mod.LLMConfigError) as err:
        llm_mod.load_hermes_config()
    assert "GRAPE_LLM_BASE_URL" in str(err.value)
    assert "No such file or directory" not in str(err.value)


def test_system_credential_wins_over_env(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("GRAPE_LLM_BASE_URL", "http://env-gateway/v1")
    monkeypatch.setattr(llm_mod, "_config_from_system_credential",
                        lambda: {"model": {"base_url": "http://db-gateway/v1",
                                           "model": "db-model", "api_key": "k"}})
    url, model, _key = llm_mod.resolve_llm_endpoint(llm_mod.load_hermes_config())
    assert (url, model) == ("http://db-gateway/v1", "db-model")


def test_hermes_config_file_wins_over_system_credential(monkeypatch, tmp_path):
    (tmp_path / "config.yaml").write_text(
        "model:\n  base_url: http://file-gateway/v1\n  model: file-model\n  api_key: k\n",
        encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(llm_mod, "_config_from_system_credential",
                        lambda: {"model": {"base_url": "http://db-gateway/v1",
                                           "model": "db-model", "api_key": "k"}})
    url, model, _key = llm_mod.resolve_llm_endpoint(llm_mod.load_hermes_config())
    assert (url, model) == ("http://file-gateway/v1", "file-model")
