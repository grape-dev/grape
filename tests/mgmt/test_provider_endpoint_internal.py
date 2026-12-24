"""Provider endpoint guard: explicit opt-in for cluster-internal providers.

Head 5e0df0de25 hardened provider endpoints to public-HTTPS only. The documented
deployment model still allows ``Worker -> Cube: internal ELB/NodePort`` (see
docs/design/global-workers.md §10.22.3), so cluster-internal
providers must be usable under an explicit operator opt-in while the default
stays strict.
"""
# 夹具使用 RFC1918/回环地址仅用于验证私网拒绝，不对应任何真实资产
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

INTERNAL = "http://10.0.0.10:31030"


def _opt_in(monkeypatch):
    """内网 Provider 只需一个开关：允许私网主机 + 其常用的 http 明文。"""
    monkeypatch.setenv(eg.PRIVATE_PROVIDER_ENDPOINT_ENV, "1")
    monkeypatch.delenv("GRAPE_ALLOW_INSECURE_HTTP", raising=False)


def test_default_gate_accepts_internal_http(monkeypatch):
    """默认放宽：无任何 env 时内网 Provider（含 http）直接可用；通用端点仍严格。"""
    monkeypatch.delenv(eg.PRIVATE_PROVIDER_ENDPOINT_ENV, raising=False)
    monkeypatch.delenv("GRAPE_ALLOW_INSECURE_HTTP", raising=False)
    assert validate_provider_endpoint_url(INTERNAL) == INTERNAL
    assert validate_provider_endpoint_url("https://10.0.0.10:31030") == \
        "https://10.0.0.10:31030"
    with pytest.raises(EndpointGuardError) as exc:
        validate_endpoint_url(INTERNAL)
    assert exc.value.code == eg.CODE_SCHEME
    with pytest.raises(EndpointGuardError) as exc:
        validate_endpoint_url("https://10.0.0.10:31030")
    assert exc.value.code == eg.CODE_PRIVATE


def test_cluster_internal_opt_in_accepts_http_private(monkeypatch):
    _opt_in(monkeypatch)
    assert validate_provider_endpoint_url(INTERNAL) == INTERNAL
    assert validate_provider_endpoint_url("https://10.0.0.10:31030") == \
        "https://10.0.0.10:31030"


def test_opt_in_does_not_relax_generic_endpoint_guard(monkeypatch):
    """Opt-in is scoped to provider configs; LLM/public endpoints stay strict."""
    _opt_in(monkeypatch)
    with pytest.raises(EndpointGuardError):
        validate_endpoint_url(INTERNAL)


def test_single_private_opt_in_does_not_allow_public_http(monkeypatch):
    """公网 http 仍需显式 HTTP 开关（默认与单开关都不放行）。"""
    monkeypatch.delenv("GRAPE_ALLOW_INSECURE_HTTP", raising=False)
    for _set in (False, True):
        if _set:
            monkeypatch.setenv(eg.PRIVATE_PROVIDER_ENDPOINT_ENV, "1")
        else:
            monkeypatch.delenv(eg.PRIVATE_PROVIDER_ENDPOINT_ENV, raising=False)
        with pytest.raises(EndpointGuardError) as exc:
            validate_provider_endpoint_url("http://example.com:3000")
        assert exc.value.code == eg.CODE_SCHEME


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


def test_worker_config_fetch_keeps_internal_without_opt_in(monkeypatch):
    """存量内网 Provider 无需任何 env：worker 拉配置默认保留。"""
    monkeypatch.delenv(eg.PRIVATE_PROVIDER_ENDPOINT_ENV, raising=False)
    monkeypatch.delenv("GRAPE_ALLOW_INSECURE_HTTP", raising=False)
    client = RuntimeClient.__new__(RuntimeClient)
    client._request = AsyncMock(return_value={"providers": [
        {"id": "11111111-1111-4111-8111-111111111111", "name": "cube-internal",
         "platform": "cubesandbox", "endpoint": INTERNAL, "api_key": "k",
         "extra_config": {}},
    ]})
    configs = asyncio.run(client.get_provider_configs())
    assert set(configs) == {"11111111-1111-4111-8111-111111111111"}
    assert configs["11111111-1111-4111-8111-111111111111"]["api_url"] == INTERNAL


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