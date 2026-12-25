from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, ROOT)



def _make_provider_configs():
    return {
        1: {
            "platform": "cubesandbox",
            "name": "cubesandbox",
            "api_url": "https://api.cube.app",
            "api_key": "cs-key-123",
            "ssl_cert_content": "-----BEGIN CERTIFICATE-----\nfake\n-----END CERTIFICATE-----",
        },
        2: {
            "platform": "devbox",
            "name": "devbox",
            "api_url": "https://devbox-test.example.com",
            "api_key": "db-key-456",
            "gateway_url": "https://{tunnel_id}-{port}.devbox-s2.hwtunnel.com",
            "gateway_ip": "10.0.0.1",
            "gateway_skip_tls_verify": True,
        },
    }


def _make_runtime_token(scope="global"):
    import hashlib, secrets
    from src.kernel.session_manager import db, db_lock
    token = "rta_" + secrets.token_urlsafe(32)
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO runtime_credentials (token_hash, name, scope, status) "
            "VALUES (?,?,?,?)",
            (hashlib.sha256(token.encode()).hexdigest(),
             f"test-{scope}-{secrets.token_hex(4)}", scope, "active"))
        db.commit()
        cred_id = c.execute("SELECT last_insert_rowid()").fetchone()[0]
    return token, cred_id



class TestFetchProviderConfigs:

    def setup_method(self):
        from src.domains.runtime.engine import cloud_worker
        cloud_worker._provider_configs = {}

    @pytest.mark.asyncio
    async def test_fetch_sets_provider_configs_global(self):
        from src.domains.runtime.engine import cloud_worker

        configs = _make_provider_configs()
        client = MagicMock()
        client.get_provider_configs = AsyncMock(return_value=configs)

        with tempfile.TemporaryDirectory() as tmpdir:
            cache_path = os.path.join(tmpdir, "provider-configs.json")
            ssl_path = os.path.join(tmpdir, "cube-rootCA.pem")
            with patch.object(cloud_worker, "_provider_configs_cache_path", lambda: cache_path), \
                 patch.object(cloud_worker, "_ssl_cert_dir", lambda: ssl_path):
                result = await cloud_worker._fetch_provider_configs(client)

            assert result == configs
            assert cloud_worker._provider_configs == configs
            assert result[1]["api_key"] == "cs-key-123"
            assert result[2]["api_key"] == "db-key-456"
            assert result[2]["gateway_ip"] == "10.0.0.1"
            assert result[2]["gateway_skip_tls_verify"] is True

    @pytest.mark.asyncio
    async def test_fetch_materializes_ssl_cert(self):
        from src.domains.runtime.engine import cloud_worker

        configs = _make_provider_configs()
        client = MagicMock()
        client.get_provider_configs = AsyncMock(return_value=configs)

        with tempfile.TemporaryDirectory() as tmpdir:
            ssl_path = os.path.join(tmpdir, "cube-rootCA.pem")
            cache_path = os.path.join(tmpdir, "provider-configs.json")
            with patch.object(cloud_worker, "_ssl_cert_dir", lambda: ssl_path), \
                 patch.object(cloud_worker, "_provider_configs_cache_path", lambda: cache_path):
                await cloud_worker._fetch_provider_configs(client)

            assert os.path.isfile(os.path.join(ssl_path, "cube-rootCA-1.pem"))
            with open(os.path.join(ssl_path, "cube-rootCA-1.pem")) as f:
                content = f.read()
            assert "BEGIN CERTIFICATE" in content
            assert content == configs[1]["ssl_cert_content"]

    @pytest.mark.asyncio
    async def test_fetch_failure_falls_back_to_memory_cache(self):
        from src.domains.runtime.engine import cloud_worker

        cached = {2: {"api_url": "http://cached", "api_key": "cached-key"}}
        cloud_worker._provider_configs = cached

        client = MagicMock()
        client.get_provider_configs = AsyncMock(side_effect=RuntimeError("network down"))

        result = await cloud_worker._fetch_provider_configs(client)
        assert result == cached
        assert result[2]["api_key"] == "cached-key"

    @pytest.mark.asyncio
    async def test_fetch_failure_falls_back_to_disk_cache(self):
        from src.domains.runtime.engine import cloud_worker

        cloud_worker._provider_configs = {}

        disk_cached = {1: {"api_url": "http://disk", "api_key": "disk-key"}}
        client = MagicMock()
        client.get_provider_configs = AsyncMock(side_effect=RuntimeError("network down"))

        with tempfile.TemporaryDirectory() as tmpdir:
            cache_path = os.path.join(tmpdir, "provider-configs.json")
            with patch.object(cloud_worker, "_provider_configs_cache_path", lambda: cache_path):
                cloud_worker._write_provider_configs_cache(disk_cached)
                result = await cloud_worker._fetch_provider_configs(client)

            assert result == disk_cached
            assert cloud_worker._provider_configs == disk_cached

    @pytest.mark.asyncio
    async def test_fetch_failure_no_cache_returns_empty(self):
        from src.domains.runtime.engine import cloud_worker

        cloud_worker._provider_configs = {}

        client = MagicMock()
        client.get_provider_configs = AsyncMock(side_effect=RuntimeError("network down"))

        with tempfile.TemporaryDirectory() as tmpdir:
            cache_path = os.path.join(tmpdir, "nonexistent.json")
            with patch.object(cloud_worker, "_provider_configs_cache_path", lambda: cache_path):
                result = await cloud_worker._fetch_provider_configs(client)

            assert result == {}

    @pytest.mark.asyncio
    async def test_fetch_empty_configs_uses_cache(self):
        from src.domains.runtime.engine import cloud_worker

        cached = {"devbox": {"api_url": "http://cached", "api_key": "k"}}
        cloud_worker._provider_configs = cached

        client = MagicMock()
        client.get_provider_configs = AsyncMock(return_value={})

        result = await cloud_worker._fetch_provider_configs(client)
        assert result == cached



class TestRefreshProviderConfigs:

    def setup_method(self):
        from src.domains.runtime.engine import cloud_worker
        cloud_worker._provider_configs = {}

    @pytest.mark.asyncio
    async def test_refresh_updates_when_config_changed(self):
        from src.domains.runtime.engine import cloud_worker

        old_configs = {"devbox": {"api_url": "http://old", "api_key": "old-key"}}
        new_configs = {"devbox": {"api_url": "http://new", "api_key": "new-key"}}
        cloud_worker._provider_configs = old_configs

        client = MagicMock()
        client.get_provider_configs = AsyncMock(return_value=new_configs)

        mock_manager = MagicMock()

        with tempfile.TemporaryDirectory() as tmpdir:
            cache_path = os.path.join(tmpdir, "pc.json")
            ssl_path = os.path.join(tmpdir, "cert.pem")
            with patch.object(cloud_worker, "_provider_configs_cache_path", lambda: cache_path), \
                 patch.object(cloud_worker, "_ssl_cert_dir", lambda: ssl_path), \
                 patch("src.domains.runtime.agents.sandbox.sandbox_manager", mock_manager):
                await cloud_worker._refresh_provider_configs(client)

        assert cloud_worker._provider_configs == new_configs
        mock_manager.invalidate_provider_cache.assert_called_once()

    @pytest.mark.asyncio
    async def test_refresh_no_change_skips_invalidate(self):
        from src.domains.runtime.engine import cloud_worker

        configs = {"devbox": {"api_url": "http://same", "api_key": "same-key"}}
        cloud_worker._provider_configs = configs

        client = MagicMock()
        client.get_provider_configs = AsyncMock(return_value=configs)

        mock_manager = MagicMock()
        with patch("src.domains.runtime.agents.sandbox.sandbox_manager", mock_manager):
            await cloud_worker._refresh_provider_configs(client)

        assert cloud_worker._provider_configs == configs
        mock_manager.invalidate_provider_cache.assert_not_called()

    @pytest.mark.asyncio
    async def test_refresh_failure_keeps_cached(self):
        from src.domains.runtime.engine import cloud_worker

        cached = {"devbox": {"api_url": "http://cached", "api_key": "k"}}
        cloud_worker._provider_configs = cached

        client = MagicMock()
        client.get_provider_configs = AsyncMock(side_effect=RuntimeError("timeout"))

        await cloud_worker._refresh_provider_configs(client)
        assert cloud_worker._provider_configs == cached



class TestSandboxManagerProviderConfigInjection:

    def test_set_provider_configs_stores_config(self):
        from src.domains.runtime.agents.sandbox.manager import SandboxManager
        mgr = SandboxManager()
        configs = _make_provider_configs()
        mgr.set_provider_configs(configs)
        assert mgr._provider_configs == configs
        assert mgr._provider_configs[1]["api_key"] == "cs-key-123"

    def test_invalidate_provider_cache_clears_cache(self):
        from src.domains.runtime.agents.sandbox.manager import SandboxManager
        mgr = SandboxManager()
        mgr._provider_cache["cubesandbox"] = (MagicMock(), 1234567890.0)
        assert len(mgr._provider_cache) == 1
        mgr.invalidate_provider_cache()
        assert len(mgr._provider_cache) == 0

    def test_select_provider_from_context_passes_config_to_factory(self):
        from src.domains.runtime.agents.sandbox.manager import SandboxManager
        from src.domains.runtime.agents.sandbox.sandbox_context import SandboxContext

        mock_provider = MagicMock()
        mock_provider.is_configured.return_value = True
        mock_health = MagicMock()
        mock_health.healthy = True
        mock_provider.health.return_value = mock_health

        received_config = {}

        def mock_factory(audit, credential, seccomp, alert_engine, config=None):
            received_config.update(config or {})
            return mock_provider

        configs = _make_provider_configs()
        mgr = SandboxManager(registry={"devbox": mock_factory})
        mgr.set_provider_configs(configs)

        ctx = SandboxContext(provider_id=2, sandbox_provider="devbox", template_id="tpl-001")
        provider, template_id = mgr._select_provider_from_context(ctx, "devbox")

        assert provider is mock_provider
        assert template_id == "tpl-001"
        assert received_config["api_url"] == "https://devbox-test.example.com"
        assert received_config["api_key"] == "db-key-456"
        assert received_config["gateway_ip"] == "10.0.0.1"
        assert received_config["gateway_skip_tls_verify"] is True

    def test_select_provider_from_context_empty_config_when_not_set(self):
        from src.domains.runtime.agents.sandbox.manager import SandboxManager
        from src.domains.runtime.agents.sandbox.sandbox_context import SandboxContext

        mock_provider = MagicMock()
        mock_provider.is_configured.return_value = True
        mock_health = MagicMock()
        mock_health.healthy = True
        mock_provider.health.return_value = mock_health

        received_config = {"sentinel": "exists"}

        def mock_factory(audit, credential, seccomp, alert_engine, config=None):
            received_config.clear()
            received_config.update(config or {})
            return mock_provider

        mgr = SandboxManager(registry={"devbox": mock_factory})

        ctx = SandboxContext(sandbox_provider="devbox")
        provider, _ = mgr._select_provider_from_context(ctx, "devbox")

        assert provider is mock_provider
        assert received_config == {}

    def test_select_provider_from_context_uses_cached_provider(self):
        import time
        from src.domains.runtime.agents.sandbox.manager import SandboxManager
        from src.domains.runtime.agents.sandbox.sandbox_context import SandboxContext

        call_count = [0]
        mock_provider = MagicMock()
        mock_provider.is_configured.return_value = True
        mock_health = MagicMock()
        mock_health.healthy = True
        mock_provider.health.return_value = mock_health

        def mock_factory(audit, credential, seccomp, alert_engine, config=None):
            call_count[0] += 1
            return mock_provider

        mgr = SandboxManager(registry={"devbox": mock_factory})
        mgr.set_provider_configs(_make_provider_configs())

        ctx = SandboxContext(sandbox_provider="devbox")
        p1, _ = mgr._select_provider_from_context(ctx, "devbox")
        assert call_count[0] == 1
        p2, _ = mgr._select_provider_from_context(ctx, "devbox")
        assert call_count[0] == 1
        assert p1 is p2

    def test_select_provider_from_context_unknown_provider_fails_closed(self):
        from src.domains.runtime.agents.sandbox.errors import SandboxProviderUnavailable
        from src.domains.runtime.agents.sandbox.manager import SandboxManager
        from src.domains.runtime.agents.sandbox.sandbox_context import SandboxContext

        mgr = SandboxManager(registry={"bwrap": lambda **kw: MagicMock()})
        mgr.set_provider_configs({"unknown_provider": {}})

        ctx = SandboxContext(sandbox_provider="unknown_provider")
        with patch("src.domains.runtime.agents.sandbox.detect.detect_capabilities", return_value={"bwrap_available": True}):
            with pytest.raises(SandboxProviderUnavailable) as exc:
                mgr._select_provider_from_context(ctx, "unknown")
        assert exc.value.code == "provider_unavailable"
        assert exc.value.reason == "not_in_registry"



class TestProviderConfigsEndpoint:

    @pytest.fixture(autouse=True)
    def _clean(self):
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            db.cursor().execute("DELETE FROM runtime_credentials")
            db.cursor().execute("DELETE FROM grape_t_sandbox_provider_config")
            db.commit()
        yield
        with db_lock:
            db.cursor().execute("DELETE FROM runtime_credentials")
            db.cursor().execute("DELETE FROM grape_t_sandbox_provider_config")
            db.commit()

    def _seed_provider_config(self, cred_id=None):
        from src.kernel.session_manager import db, db_lock
        from src.kernel.crypto import encrypt
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO grape_t_sandbox_provider_config (platform, endpoint, api_key_enc, extra_config, enabled, runtime_credential_id) "
                "VALUES (?,?,?,?,1,?)",
                ("devbox", "https://devbox-test.example.com",
                 encrypt("db-key-456"),
                 json.dumps({"gateway_url": "https://{tunnel}-{port}.devbox-s2.hwtunnel.com"}),
                 cred_id or 0))
            db.commit()

    def _client(self):
        return TestClient(__import__("src.api.main", fromlist=["app"]).app)

    def test_system_scope_can_access_provider_configs(self):
        token, _cid = _make_runtime_token(scope="system")
        self._seed_provider_config(cred_id=_cid)
        c = self._client()
        r = c.get("/api/runtime/provider-configs", headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 200
        providers = r.json()["providers"]
        assert len(providers) == 1
        p = providers[0]
        assert p["endpoint"] == "https://devbox-test.example.com"
        assert p["api_key"] == "db-key-456"
        assert "gateway_url" in p["extra_config"]

    def test_system_scope_cannot_see_others_providers(self):
        token, _cid = _make_runtime_token(scope="system")
        self._seed_provider_config(cred_id=_cid + 999)
        c = self._client()
        r = c.get("/api/runtime/provider-configs", headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 200
        assert r.json()["providers"] == []

    def test_user_scope_unbound_gets_empty(self):
        self._seed_provider_config()
        token, _cid = _make_runtime_token(scope="user")
        c = self._client()
        r = c.get("/api/runtime/provider-configs", headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 200
        assert r.json()["providers"] == []

    def test_repo_scope_unbound_gets_empty(self):
        self._seed_provider_config()
        token, _cid = _make_runtime_token(scope="repo")
        c = self._client()
        r = c.get("/api/runtime/provider-configs", headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 200
        assert r.json()["providers"] == []

    def test_no_token_401(self):
        c = self._client()
        r = c.get("/api/runtime/provider-configs")
        assert r.status_code == 401

    def test_empty_db_returns_empty_configs(self):
        token, _cid = _make_runtime_token(scope="system")
        c = self._client()
        r = c.get("/api/runtime/provider-configs", headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 200
        assert r.json()["providers"] == []
