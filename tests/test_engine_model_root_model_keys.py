"""read_hermes_model_config 根级 model 键归位回归测试（2026-12-03 部署事故）。

背景：hermes `configure-model.sh` 实际产出「顶层 provider/base_url/api_base +
标量 model」写法；hermes 加载时 `_normalize_root_model_keys` 自动归位为
model:{default, provider, base_url}，而 grape 侧 read_hermes_config 此前只认
dict 形态的 model 段 → 标量 model 使 default_model 空、网关解析为空
→ provider_check 误判 "provider not usable: no (base_url, api_key) target
(model.default is not configured)" → 引擎注册被拒（healthy=0）。

本文件守住三种归位（只在 model.* 为空时兜底，不覆盖显式配置）：
1. 标量 model + 根级 provider/base_url；
2. api_base 别名（OpenAI-SDK/LiteLLM 惯用名）；
3. 显式 model.* 不被根级键覆盖。
"""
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
        """标量 model + 根级 provider/base_url → default 与网关都可解析。"""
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
        """根级 api_base 是 base_url 别名（model.base_url 为空时兜底）。"""
        home = _write_home(tmp_path, API_BASE_LAYOUT)
        cfg = engine_model.read_hermes_model_config(home)
        assert cfg is not None
        first = cfg["targets"][0]
        assert first["base_url"] == "https://gw-alt.example.com/v1"

    def test_explicit_model_section_not_overridden(self, tmp_path):
        """显式 model.* 优先，根级 provider/base_url 不得覆盖。"""
        home = _write_home(tmp_path, EXPLICIT_WINS_LAYOUT)
        cfg = engine_model.read_hermes_model_config(home)
        assert cfg is not None
        assert cfg["default_model"] == "m-explicit"
        first = cfg["targets"][0]
        assert first["base_url"] == "https://model-level.example.com/v1"
