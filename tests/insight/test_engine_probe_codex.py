import os
import sys

SRC_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "src")
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

os.environ.setdefault("GITCODE_API_TOKEN", "test_token")


def _reg():
    import src.domains.runtime.engine.registry
    from src.domains.runtime.engine.descriptor import get_registry
    return get_registry()


def _probe_cmds():
    return _reg().probe_commands()


class TestDispatcherProbeCommands:

    def test_codex_in_probe_commands(self):
        assert "codex" in _probe_cmds()

    def test_codex_probe_command_format(self):
        cmd = _probe_cmds()["codex"]
        assert cmd[0] == "codex"
        assert "exec" in cmd
        assert "--json" in cmd
        assert "--sandbox" in cmd
        assert "danger-full-access" in cmd
        assert "hello" in cmd

    def test_codex_probe_returns_result_not_skip(self):
        from src.domains.runtime.engine.probe_dispatch import probe_deep
        result = probe_deep("codex", "")
        assert result["status"] != "skip"

    def test_unknown_engine_returns_skip(self):
        from src.domains.runtime.engine.probe_dispatch import probe_deep
        assert probe_deep("unknown-engine", "")["status"] == "skip"

    def test_all_known_engines_covered(self):
        reg = _reg()
        from src.domains.runtime.engine import probe_dispatch
        cmds = reg.probe_commands()
        for eng, d in reg.all().items():
            if d["probe"]["mode"] == "cli_run":
                assert eng in cmds, f"{eng} (probe.mode=cli_run) 缺探活命令"
            elif d["probe"]["mode"] == "acp_handshake":
                assert d["probe"].get("impl") in probe_dispatch._ACP_IMPLS, \
                    f"{eng} (probe.mode=acp_handshake) 缺已注册的 probe.impl"


class TestBothLoopsShareDispatcher:

    def test_worker_and_insight_delegate_to_same_dispatcher(self):
        from src.domains.runtime.engine import agent, probe_dispatch
        from src.domains.insight.observability import engine_probe
        import inspect
        w = inspect.getsource(agent._probe_engine_worker)
        i = inspect.getsource(engine_probe._probe_engine)
        assert "probe_deep" in w and "probe_dispatch" in w
        assert "probe_deep" in i and "probe_dispatch" in i
        assert callable(probe_dispatch.probe_deep)

    def test_hwcloud_probed_via_acp_impl(self, monkeypatch):
        from src.domains.runtime.engine import probe_dispatch
        from src.domains.insight.observability import engine_probe
        monkeypatch.setattr(
            probe_dispatch, "_ACP_IMPLS",
            {**probe_dispatch._ACP_IMPLS,
             "hwcloud_acp": ("tests.insight.test_engine_probe_codex", "_fake_hwcloud_impl")},
        )
        result = engine_probe._probe_engine("hwcloud", "/opt/hwc")
        assert result == {"status": "ok", "via": "hwcloud_acp"}


def _fake_hwcloud_impl(cli_path):
    return {"status": "ok", "via": "hwcloud_acp"}
