import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
import src.domains.runtime.engine.registry

from src.domains.runtime.engine.descriptor import get_registry, EngineDescriptorRegistry


def test_s1_descriptor_discoverable_and_schema_valid(engine):
    reg = get_registry()
    d = reg.get(engine)
    assert d is not None, f"{engine} 不可被 registry 发现"
    assert d["canonical"] == engine
    assert d["protocol"] in ("acp", "ndjson", "uhp", "ghost")
    assert d["discover"]["cli"], "discover.cli 必备"
    assert d["display"]["name"], "display.name 必备"
    assert d["probe"]["mode"] in ("cli_run", "acp_handshake", "none")
    assert isinstance(d["capabilities"].get("sandbox_installable"), bool)


def test_s1_registry_schema_validation_rejects_bad_file(tmp_path):
    bad = tmp_path / "bad-engine.json"
    bad.write_text('{"canonical": "bad-engine", "protocol": "bogus"}', encoding="utf-8")
    from src.domains.runtime.engine.descriptor import DescriptorValidationError
    reg = EngineDescriptorRegistry(str(tmp_path))
    assert reg.get("bad-engine") is None, "坏 descriptor 不得进入注册表"
    assert "bad-engine" in reg.invalid, reg.invalid
    assert str(bad) in reg.invalid["bad-engine"], "校验错误须携带 descriptor 文件路径"
    with pytest.raises(DescriptorValidationError):
        EngineDescriptorRegistry._validate(
            {"canonical": "bad-engine", "protocol": "bogus"}, str(bad), "bad-engine")


def test_s1_executor_registration_consistent(engine):
    from src.domains.runtime.agents import executor
    reg = get_registry()
    d = reg.get(engine)
    if engine in executor._BACKENDS:
        assert d is not None, f"{engine} 已注册 _BACKENDS 但缺 descriptor"
        if d["protocol"] == "acp":
            b = executor._BACKENDS[engine]
            assert callable(getattr(b, "acp_backend", None)), \
                f"{engine} protocol=acp 但注册 backend 缺 acp_backend() 钩子"
    else:
        assert d.get("protocol") == "ghost" or engine == "cursor", \
            f"descriptor {engine} 未注册 _BACKENDS 且非 ghost——接入半完成"


def test_s1_drift_guard_green():
    from scripts.engine_descriptor_drift import collect_drift
    assert collect_drift() == []
