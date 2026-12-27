from __future__ import annotations

from src.domains.runtime.engine.local_probe import probe_local_engines
from src.domains.runtime.engine.descriptor import get_registry


class TestLocalAcpDeepCheckGate:

    def test_hermes_gets_acp_probe_flag(self):
        engines = [
            {"name": "hermes", "installed": True, "cli_path": "/bin/true"},
            {"name": "opencode", "installed": True, "cli_path": "/bin/true"},
        ]
        out = {r["name"]: r for r in probe_local_engines(
            [{"name": n, "installed": True, "cli_path": ""}
             for n in ("hermes", "opencode", "dsh")])}
        assert out["hermes"].get("acp_probe") is True
        assert "acp_probe" not in out["opencode"]
        assert "acp_probe" not in out["dsh"]

    def test_registry_bit_hermes_only(self):
        reg = get_registry()
        assert reg.probe_local_acp_deep_check("hermes") is True
        for other in ("opencode", "hwcloud", "aishell-dsh", "dsh", "codearts"):
            assert reg.probe_local_acp_deep_check(other) is False, other

    def test_registry_unknown_name_is_false(self):
        assert get_registry().probe_local_acp_deep_check("no-such-engine") is False
        assert get_registry().probe_local_acp_deep_check(None) is False

    def test_descriptor_field_present_on_hermes(self):
        d = get_registry().get("hermes")
        assert d is not None
        assert d.get("probe", {}).get("local_acp_deep_check") is True
