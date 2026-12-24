"""Provider endpoint guard: explicit opt-in for cluster-internal providers.

The documented deployment model allows ``Worker -> Cube: internal ELB/NodePort``
(see docs/design/global-workers.md §10.22.3), so cluster-internal providers must
be usable under explicit operator opt-ins while the default stays strict public
HTTPS.
"""
# 夹具使用文档保留地址段/回环地址仅用于验证私网拒绝，不对应任何真实资产
import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.domains.mgmt.admin import sandbox_providers as sp
from src.domains.runtime.agents.sandbox.manager import SandboxManager
from src.domains.runtime.agents.sandbox.sandbox_context import SandboxContext
from src.domains.runtime.engine.client import RuntimeClient
from src.kernel import endpoint_guard as eg
from src.kernel.endpoint_guard import (
    EndpointGuardError,
    validate_endpoint_url,
    validate_provider_endpoint_url,
)

INTERNAL_HOST = "198.51.100.10"
INTERNAL = f"http://{INTERNAL_HOST}:31030"
INTERNAL_HTTPS = f"https://{INTERNAL_HOST}:31030"


def _opt_in(monkeypatch):
    monkeypatch.setenv(eg.PRIVATE_PROVIDER_ENDPOINT_ENV, "1")
    monkeypatch.setenv("GRAPE_ALLOW_INSECURE_HTTP", "1")


def test_default_gate_still_rejects_internal_http(monkeypatch):
    monkeypatch.delenv(eg.PRIVATE_PROVIDER_ENDPOINT_ENV, raising=False)
    monkeypatch.delenv("GRAPE_ALLOW_INSECURE_HTTP", raising=False)
    with pytest.raises(EndpointGuardError) as exc:
        validate_provider_endpoint_url(INTERNAL)
    assert exc.value.code == eg.CODE_SCHEME
    with pytest.raises(EndpointGuardError) as exc:
        validate_provider_endpoint_url(INTERNAL_HTTPS)
    assert exc.value.code == eg.CODE_PRIVATE
    with pytest.raises(EndpointGuardError) as exc:
        validate_provider_endpoint_url("http://devbox.example.com")
    assert exc.value.code == eg.CODE_SCHEME
    with pytest.raises(EndpointGuardError) as exc:
        validate_provider_endpoint_url("ftp://198.51.100.10:31030")
    assert exc.value.code == eg.CODE_SCHEME


def test_cluster_internal_opt_in_accepts_http_private(monkeypatch):
    _opt_in(monkeypatch)
    assert validate_provider_endpoint_url(INTERNAL) == INTERNAL
    assert validate_provider_endpoint_url(INTERNAL_HTTPS) == INTERNAL_HTTPS


def test_private_opt_in_only_allows_https_private_rejects_http(monkeypatch):
    monkeypatch.setenv(eg.PRIVATE_PROVIDER_ENDPOINT_ENV, "1")
    monkeypatch.delenv("GRAPE_ALLOW_INSECURE_HTTP", raising=False)
    with pytest.raises(EndpointGuardError) as exc:
        validate_provider_endpoint_url(INTERNAL)
    assert exc.value.code == eg.CODE_SCHEME
    assert validate_provider_endpoint_url(INTERNAL_HTTPS) == INTERNAL_HTTPS


def test_http_opt_in_only_rejects_private_host(monkeypatch):
    monkeypatch.delenv(eg.PRIVATE_PROVIDER_ENDPOINT_ENV, raising=False)
    monkeypatch.setenv("GRAPE_ALLOW_INSECURE_HTTP", "1")
    with pytest.raises(EndpointGuardError) as exc:
        validate_provider_endpoint_url(INTERNAL)
    assert exc.value.code == eg.CODE_PRIVATE
    with pytest.raises(EndpointGuardError) as exc:
        validate_provider_endpoint_url(INTERNAL_HTTPS)
    assert exc.value.code == eg.CODE_PRIVATE
    assert validate_provider_endpoint_url("http://example.com:3000") == \
        "http://example.com:3000"


def test_opt_in_does_not_relax_generic_endpoint_guard(monkeypatch):
    """Opt-in is scoped to provider configs; LLM/public endpoints stay strict."""
    _opt_in(monkeypatch)
    with pytest.raises(EndpointGuardError) as exc:
        validate_endpoint_url(INTERNAL)
    assert exc.value.code == eg.CODE_PRIVATE


def test_admin_write_boundary_allows_internal_under_opt_in(monkeypatch):
    _opt_in(monkeypatch)
    assert sp._validated_provider_endpoint(INTERNAL) == INTERNAL


def test_worker_config_fetch_keeps_internal_provider_under_opt_in(monkeypatch):
    _opt_in(monkeypatch)
    client = RuntimeClient.__new__(RuntimeClient)
    client._request = AsyncMock(return_value={"providers": [
        {"id": "11111111-1111-4111-8111-111111111111", "name": "cube-internal",
         "platform": "cubesandbox", "endpoint": INTERNAL, "api_key": "k",
         "extra_config": {}},
    ]})
    configs = asyncio.run(client.get_provider_configs())
    assert set(configs) == {"11111111-1111-4111-8111-111111111111"}
    assert configs["11111111-1111-4111-8111-111111111111"]["api_url"] == INTERNAL


def test_worker_config_fetch_drops_internal_without_opt_in(monkeypatch):
    monkeypatch.delenv(eg.PRIVATE_PROVIDER_ENDPOINT_ENV, raising=False)
    monkeypatch.delenv("GRAPE_ALLOW_INSECURE_HTTP", raising=False)
    client = RuntimeClient.__new__(RuntimeClient)
    client._request = AsyncMock(return_value={"providers": [
        {"id": "11111111-1111-4111-8111-111111111111", "name": "cube-internal",
         "platform": "cubesandbox", "endpoint": INTERNAL, "api_key": "k",
         "extra_config": {}},
    ]})
    assert asyncio.run(client.get_provider_configs()) == {}


def test_sandbox_manager_gate_accepts_internal_under_opt_in(monkeypatch, caplog):
    _opt_in(monkeypatch)
    caplog.set_level(logging.INFO)
    received = {}
    mock_provider = MagicMock()
    mock_provider.is_configured.return_value = True
    mock_provider.health.return_value = MagicMock(healthy=True)

    def _factory(**kwargs):
        received.update(kwargs)
        return mock_provider

    manager = SandboxManager(registry={"devbox": _factory})
    manager.set_provider_configs({
        8: {"platform": "devbox", "api_url": INTERNAL, "api_key": "k"}})
    ctx = SandboxContext(provider_id=8, sandbox_provider="devbox", template_id="tpl-1")

    provider, template_id = manager._select_provider_from_context(ctx, "devbox")
    assert provider is mock_provider
    assert template_id == "tpl-1"
    assert received["config"]["api_url"] == INTERNAL
    assert not [r for r in caplog.records if "[provider-endpoint]" in r.getMessage()]
