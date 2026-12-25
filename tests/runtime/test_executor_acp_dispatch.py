import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import src.domains.runtime.engine.registry
from src.domains.runtime.agents import executor


class _FakeAcpBackend:
    name = "fake-acp"
    binary = "fake-acp"

    def __init__(self):
        self.calls = []

    def get_env(self, account="", user_id=""):
        self.calls.append(("get_env", account, user_id))
        return {}

    def prepare_env(self, env, cwd=""):
        self.calls.append(("prepare_env", cwd))
        return "/tmp/fake-auth.tok"

    def stream_execute(self, prompt, cwd, session_id="", env=None,
                       max_exec_seconds=600, agent_label=""):
        self.calls.append(("stream_execute", prompt, cwd, session_id))
        yield ("text", "hello")
        yield ("done", {"exit_code": 0, "text": "hello", "oc_session_id": session_id,
                        "errors": [], "stderr": ""})


class _FakeAcpRuntime:
    name = "fake-acp"
    binary = "fake-acp"

    def __init__(self):
        self.acp = _FakeAcpBackend()

    def acp_backend(self):
        return self.acp


def _stream(backend_name, events):
    evts = []
    for evt in executor.stream_agent(
        "hi", cwd="/tmp", session_id="", event_type="chat",
        backend_name=backend_name, max_exec_seconds=30,
    ):
        evts.append(evt)
    return evts


class TestAcpCapabilityDispatch:
    def test_acp_backend_hook_routes_to_acp_stream(self, monkeypatch):
        shell = _FakeAcpRuntime()
        monkeypatch.setitem(executor._BACKENDS, "fake-acp", shell)
        evts = _stream("fake-acp", None)
        assert shell.acp.calls[0][0] == "get_env"
        assert shell.acp.calls[-1][0] == "stream_execute"
        types = [e[0] for e in evts]
        assert "text" in types and "done" in types
        done = dict(evts)[-1] if False else next(d for t, d in evts if t == "done")
        assert done["exit_code"] == 0

    def test_prepare_env_hook_fires_after_env_extra(self, monkeypatch):
        shell = _FakeAcpRuntime()
        monkeypatch.setitem(executor._BACKENDS, "fake-acp", shell)
        _stream("fake-acp", None)
        kinds = [c[0] for c in shell.acp.calls]
        assert kinds.index("get_env") < kinds.index("prepare_env") < kinds.index("stream_execute")

    def test_no_acp_hook_falls_to_cli_path(self, monkeypatch):
        b = executor._BACKENDS["opencode"]
        assert not callable(getattr(b, "acp_backend", None))

    def test_hermes_hwcloud_aishell_registered_backends_expose_hook(self):
        for name in ("hermes", "hwcloud", "aishell-dsh"):
            b = executor.get_backend(name)
            assert callable(getattr(b, "acp_backend", None)), f"{name} 缺 acp_backend() 钩子"

    def test_name_branches_are_gone(self):
        import inspect
        src = inspect.getsource(executor.stream_agent)
        assert 'backend_name == "hermes"' not in src
        assert 'backend_name == "hwcloud"' not in src
        assert 'backend_name == "aishell-dsh"' not in src
        assert not hasattr(executor, "_stream_hermes_acp")
        assert not hasattr(executor, "_stream_hwcloud_acp")
        assert not hasattr(executor, "_stream_aishell_dsh_acp")
        assert hasattr(executor, "_stream_acp")
