import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


def _cloud_entry(name="hermes:hermes-git-acp:s2:4", rid=25):
    return {"name": name, "version": "1.0", "healthy": True, "installed": True,
            "cli_path": "", "provider": "cubesandbox", "runtime_type": "cloud",
            "runtime_info": '{"engine_type": "hermes"}'}


def _local_entry(name="hermes"):
    return {"name": name, "version": "1.0", "healthy": True, "installed": True,
            "cli_path": "/usr/local/bin/hermes", "provider": "", "runtime_type": "local",
            "runtime_info": "{}"}


@pytest.fixture
def client():
    c = MagicMock()
    c.reset_session = AsyncMock()
    c.register = AsyncMock(return_value=([25], {"runtimes": []}))
    c.recover_orphans = AsyncMock()
    c.runtimes_detail = AsyncMock(return_value={"runtimes": []})
    return c


def _run(coro):
    return asyncio.get_event_loop().run_until_complete(coro) if False else asyncio.run(coro)


class TestCloudModeReregister:
    def test_cloud_prev_reanchors_cloud_list(self, client):
        from src.domains.runtime.engine.agent import _reregister
        prev = [_cloud_entry()]
        _run(_reregister(client, prev, "dev", cli_version="1.0"))
        registered = client.register.call_args[0][0]
        assert registered == prev, f"云模式重注册必须锚定原列表, 实际: {registered}"
        assert all(r["runtime_type"] == "cloud" for r in registered)

    def test_cloud_prev_never_local_discovery(self, client):
        from src.domains.runtime.engine.agent import _reregister
        with patch("src.domains.runtime.engine.agent._discover_local_runtimes",
                   side_effect=AssertionError("云模式不得本地重发现")) as _disc:
            _run(_reregister(client, [_cloud_entry()], "dev", cli_version="1.0"))
            _disc.assert_not_called()

    def test_local_mode_keeps_c1_rediscovery(self, client):
        from src.domains.runtime.engine.agent import _reregister
        local_found = [_local_entry("opencode"), _local_entry("aishell-dsh")]
        with patch("src.domains.runtime.engine.agent._discover_local_runtimes",
                   return_value=local_found), \
             patch("src.domains.runtime.engine.agent._scan_local_skills", return_value=[]):
            _run(_reregister(client, [_local_entry()], "dev", cli_version="1.0"))
        registered = client.register.call_args[0][0]
        assert registered == local_found, "本机模式 C1 重发现语义不得变化"

    def test_empty_prev_keeps_c1(self, client):
        from src.domains.runtime.engine.agent import _reregister
        local_found = [_local_entry()]
        with patch("src.domains.runtime.engine.agent._discover_local_runtimes",
                   return_value=local_found), \
             patch("src.domains.runtime.engine.agent._scan_local_skills", return_value=[]):
            _run(_reregister(client, [], "dev", cli_version="1.0"))
        assert client.register.call_args[0][0] == local_found

    def test_cloud_returns_original_rids(self, client):
        from src.domains.runtime.engine.agent import _reregister
        client.register = AsyncMock(return_value=([22, 25], {}))
        rr = _run(_reregister(client, [_cloud_entry("op:x"), _cloud_entry("h:x")], "dev", cli_version="1.0"))
        assert rr is not None
        runtime_ids, _ebr, installed = rr
        assert runtime_ids == [22, 25]
