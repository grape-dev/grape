import pytest


class TestDescriptorSandboxFields:
    def test_probe_cli_defaults_and_overrides(self):
        from src.domains.runtime.engine.descriptor import get_registry
        reg = get_registry()
        inst = [c for c, d in reg.all().items()
                if d["capabilities"]["sandbox_installable"]]
        assert sorted(inst) == ["codearts", "codex", "hermes", "hwcloud", "opencode"]
        for c in inst:
            d = reg.get(c)
            cli = d.get("sandbox", {}).get("probe_cli", c)
            assert cli, f"{c} 缺 sandbox.probe_cli"
        assert reg.get("hwcloud")["sandbox"]["probe_cli"] == "aishell"

    def test_acp_deep_check_only_hermes(self):
        from src.domains.runtime.engine.descriptor import get_registry
        reg = get_registry()
        for c, d in reg.all().items():
            flag = bool(d.get("sandbox", {}).get("acp_deep_check"))
            assert flag == (c == "hermes"), f"{c} acp_deep_check 漂移"

    def test_sandbox_probe_list_matches_legacy_whitelist(self):
        from src.domains.runtime.engine.descriptor import get_registry
        derived = set(get_registry().sandbox_probe_engines())
        legacy = {"hermes", "opencode", "codearts", "codex", "aishell"}
        assert derived == legacy, f"派生白名单漂移: {derived}"


class TestCubeSandboxDispatch:
    def test_whitelist_derived_not_hand_copied(self):
        import inspect
        from src.domains.runtime.agents.sandbox.backends import cubesandbox
        src = inspect.getsource(cubesandbox)
        assert '_PROBE_WHITELIST = (' not in src, "白名单不得再手抄（B5 散点）"
        assert cubesandbox.CubeSandboxAdapter._PROBE_WHITELIST, "派生白名单非空"

    def test_deep_check_dispatch_by_descriptor(self, monkeypatch):
        from src.domains.runtime.agents.sandbox.backends import cubesandbox
        cls = cubesandbox.CubeSandboxAdapter
        assert cls._box_acp_deep_check("hermes") is True
        assert cls._box_acp_deep_check("aishell") is False
        assert cls._box_acp_deep_check("opencode") is False
        import inspect
        src = inspect.getsource(cls)
        deep_src = inspect.getsource(cls._box_acp_deep_check)
        assert '"hermes"' not in deep_src, "深检派发不得按名字分支"
