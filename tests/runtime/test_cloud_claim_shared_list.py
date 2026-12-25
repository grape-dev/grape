from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from src.domains.runtime.engine import agent as agent_mod
from src.domains.runtime.engine import cloud_worker as cw


def _tpl(engine="hermes", tid="tpl-001"):
    return {
        "provider": "devbox", "platform": "devbox", "provider_id": 3,
        "scope": "system", "template_id": tid, "name": tid, "engines": [engine],
    }


class TestFastInstallTriggeredCloudGuard:
    def test_cloud_mode_never_scans_local_path(self, monkeypatch):
        monkeypatch.setenv("GRAPE_RUNTIME_MODE", "cloud_worker")
        monkeypatch.setattr(agent_mod, "_scan_installed_cheap",
                            lambda: [{"name": "hermes", "installed": True, "cli_path": ""}])
        installed = [{"name": "hermes:tpl-x:test-sandbox:pid", "runtime_type": "cloud"}]
        assert agent_mod._fast_install_triggered(installed) == []

    def test_cloud_mode_via_provider_env(self, monkeypatch):
        monkeypatch.delenv("GRAPE_RUNTIME_MODE", raising=False)
        monkeypatch.setenv("CLOUD_WORKER_PROVIDER", "cubesandbox")
        monkeypatch.setattr(agent_mod, "_scan_installed_cheap",
                            lambda: [{"name": "opencode", "installed": True, "cli_path": ""}])
        assert agent_mod._fast_install_triggered([]) == []

    def test_local_mode_still_detects_new_engine(self, monkeypatch):
        monkeypatch.delenv("GRAPE_RUNTIME_MODE", raising=False)
        monkeypatch.delenv("CLOUD_WORKER_PROVIDER", raising=False)
        monkeypatch.setattr(agent_mod, "_scan_installed_cheap",
                            lambda: [{"name": "opencode", "installed": True, "cli_path": ""}])
        assert agent_mod._fast_install_triggered([])


class TestRefreshTemplatesFailureSignal:
    @pytest.mark.asyncio
    async def test_empty_templates_is_empty_not_none(self):
        client = MagicMock()
        client.get_templates = AsyncMock(return_value=[])
        rid_map, deleted, runtimes = await cw._refresh_templates(client, {"device_name": "d"})
        assert rid_map == {}
        assert deleted == set()
        assert runtimes == [], "真空模板必须返回 []，调用方据此清空引擎清单"
        client.register.assert_not_called()

    @pytest.mark.asyncio
    async def test_none_templates_is_unknown_not_empty(self):
        client = MagicMock()
        client.get_templates = AsyncMock(return_value=None)
        rid_map, deleted, runtimes = await cw._refresh_templates(client, {"device_name": "d"})
        assert (rid_map, deleted, runtimes) == (None, set(), None)

    @pytest.mark.asyncio
    async def test_exception_is_none_not_empty_list(self):
        client = MagicMock()
        client.get_templates = AsyncMock(side_effect=RuntimeError("499 / timeout"))
        rid_map, deleted, runtimes = await cw._refresh_templates(client, {"device_name": "d"})
        assert (rid_map, deleted, runtimes) == (None, set(), None)

    @pytest.mark.asyncio
    async def test_success_still_returns_runtimes(self):
        client = MagicMock()
        client.get_templates = AsyncMock(return_value=[_tpl()])
        client.register = AsyncMock(return_value=([42], ""))
        rid_map, deleted, runtimes = await cw._refresh_templates(client, {"device_name": "d"})
        assert runtimes and runtimes[0]["name"].startswith("hermes:")
        assert rid_map == {"hermes:tpl-001:devbox:3": 42}


class TestSharedRuntimeIdsContract:
    @pytest.mark.asyncio
    async def test_cloud_run_loop_passes_shared_runtime_ids(self, monkeypatch):
        captured = {}

        async def fake_run_loop(client, runtime_ids, **kwargs):
            captured["obj_is_same"] = runtime_ids is ids
            captured["kwargs_installed_is_live"] = kwargs.get("installed") is not None
            runtime_ids.append(17860)

        ids = [17859]
        monkeypatch.setattr(agent_mod, "_run_loop", fake_run_loop)
        cfg = {"poll_interval": 1, "heartbeat_interval": 1, "max_concurrent": 1}
        await cw._cloud_run_loop(MagicMock(), ids, cfg, {}, [], "dev")

        assert captured["obj_is_same"] is True
        assert captured["kwargs_installed_is_live"] is True
        assert 17860 in ids


class TestEmptyIdsWarnInterval:

    def test_default_is_named_constant(self, monkeypatch):
        monkeypatch.delenv("RUNTIME_EMPTY_IDS_WARN_INTERVAL", raising=False)
        assert agent_mod._empty_ids_warn_interval() == agent_mod.EMPTY_IDS_WARN_INTERVAL_DEFAULT
        assert agent_mod.EMPTY_IDS_WARN_INTERVAL_DEFAULT > 0

    def test_env_override_is_honored(self, monkeypatch):
        monkeypatch.setenv("RUNTIME_EMPTY_IDS_WARN_INTERVAL", "5")
        assert agent_mod._empty_ids_warn_interval() == 5.0

    def test_invalid_env_falls_back_to_default(self, monkeypatch):
        for bad in ("", "abc", "0", "-3"):
            monkeypatch.setenv("RUNTIME_EMPTY_IDS_WARN_INTERVAL", bad)
            assert agent_mod._empty_ids_warn_interval() == agent_mod.EMPTY_IDS_WARN_INTERVAL_DEFAULT
