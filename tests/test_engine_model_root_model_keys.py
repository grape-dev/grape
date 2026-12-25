import os
import sys
import textwrap

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, ROOT)

from src.domains.runtime.engine import engine_model


def _write_home(tmp_path, text):
    home = tmp_path / "hermes-home"
    home.mkdir(exist_ok=True)
    (home / "config.yaml").write_text(textwrap.dedent(text), encoding="utf-8")
    return str(home)


ROOT_LAYOUT = """\
    model: hwdevspace/glm-5.2
    provider: custom
    base_url: https://gw.example.com/v1
    providers:
      custom:
        api: https://gw.example.com/v1
        name: custom
        key_env: HERMES_TEST_KEY
"""

API_BASE_LAYOUT = """\
    model:
      default: hwdevspace/glm-5.2
      provider: custom
    api_base: https://gw-alt.example.com/v1
    providers:
      custom:
        api: https://gw.example.com/v1
        key_env: HERMES_TEST_KEY
"""

EXPLICIT_WINS_LAYOUT = """\
    model:
      default: m-explicit
      provider: custom
      base_url: https://model-level.example.com/v1
      api_key: ${HERMES_TEST_KEY}
    provider: root-provider
    base_url: https://root-level.example.com/v1
"""


@pytest.fixture(autouse=True)
def _key(monkeypatch):
    monkeypatch.setenv("HERMES_TEST_KEY", "sk-test")


class TestRootModelKeyNormalization:
    def test_scalar_model_and_root_gateway(self, tmp_path):
        home = _write_home(tmp_path, ROOT_LAYOUT)
        cfg = engine_model.read_hermes_model_config(home)
        assert cfg is not None
        assert cfg["default_model"] == "hwdevspace/glm-5.2"
        first = cfg["targets"][0]
        assert first["base_url"] == "https://gw.example.com/v1"
        assert first["api_key"] == "sk-test"
        assert "hwdevspace/glm-5.2" in first["models"]
        assert not [w for w in cfg["warnings"] if "model.default is not configured" in w]

    def test_api_base_alias(self, tmp_path):
        home = _write_home(tmp_path, API_BASE_LAYOUT)
        cfg = engine_model.read_hermes_model_config(home)
        assert cfg is not None
        first = cfg["targets"][0]
        assert first["base_url"] == "https://gw-alt.example.com/v1"

    def test_explicit_model_section_not_overridden(self, tmp_path):
        home = _write_home(tmp_path, EXPLICIT_WINS_LAYOUT)
        cfg = engine_model.read_hermes_model_config(home)
        assert cfg is not None
        assert cfg["default_model"] == "m-explicit"
        first = cfg["targets"][0]
        assert first["base_url"] == "https://model-level.example.com/v1"
