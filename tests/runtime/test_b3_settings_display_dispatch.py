import inspect

import pytest


class TestDescriptorPageType:
    def test_hwcloud_page_type_is_legacy_aishell(self):
        from src.domains.runtime.engine.descriptor import get_registry
        reg = get_registry()
        assert reg.page_type("hwcloud") == "aishell"

    def test_page_type_defaults_canonical(self):
        from src.domains.runtime.engine.descriptor import get_registry
        reg = get_registry()
        for c in reg.all():
            _override = {"hwcloud": "aishell", "codearts-acp": "codearts"}
            expected = _override.get(c, c)
            assert reg.page_type(c) == expected, f"{c} page_type 漂移"

    def test_device_types_flag_matches_legacy_tuple(self):
        from src.domains.runtime.engine.descriptor import get_registry
        got = {c for c, d in get_registry().all().items()
               if d.get("display", {}).get("device_types")}
        assert got == {"hermes", "opencode", "codearts", "codex", "atomcode", "mock-acp"}


class TestEngineTypeOfFrozen:

    @pytest.fixture()
    def f(self):
        from src.domains.mgmt.routes import settings as s
        return s._engine_type_of

    @pytest.mark.parametrize("name,expected", [
        ("hermes-t1", "hermes"),
        ("hwcloud-prod", "aishell"),
        ("aishell-1", "aishell"),
        ("aishell-dsh-t1", "aishell-dsh"),
        ("opencode-dev", "opencode"),
        ("my-hermes-2", "hermes"),
        ("x-aishell-9", "aishell"),
        ("x-hwcloud-9", "aishell"),
        ("x-codearts-codex-1", "codearts"),
        ("y-codex-atomcode-1", "codex"),
        ("x-atomcode-3", "atomcode"),
        ("", ""),
        ("unknown-engine", ""),
    ])
    def test_labels(self, f, name, expected):
        rt = {"instance_name": name, "name": name}
        assert f(rt) == expected, f"_engine_type_of({name!r}) 行为漂移"


class TestSettingsSourceConverged:
    def test_no_hardcoded_hwcloud_page_label(self):
        from src.domains.mgmt.routes import settings
        src = inspect.getsource(settings)
        assert 'if c == "hwcloud"' not in src, "page_type 特例应经 descriptor 派生"
        assert 'if c == "aishell-dsh"' not in src, "page_type 特例应经 descriptor 派生"

    def test_no_hand_copied_known_tuple(self):
        from src.domains.mgmt.routes import settings
        src = inspect.getsource(settings)
        assert '_KNOWN = [("hermes"' not in src, "设备视图清单应经 descriptor 派生"
        assert "page_type" in src, "标签应经 registry.page_type 派生"
