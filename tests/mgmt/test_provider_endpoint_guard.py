"""Provider endpoint guard: write boundary, worker fetch boundary and use gate."""
# 夹具使用文档保留地址段/回环/元数据地址仅用于验证私网拒绝，不对应任何真实资产
import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from src.domains.mgmt.admin import sandbox_providers as sp
from src.domains.runtime.agents.sandbox.manager import SandboxManager
from src.domains.runtime.agents.sandbox.sandbox_context import SandboxContext
from src.domains.runtime.engine.client import RuntimeClient


def _create_body(**overrides):
    body = dict(name="ep-guard", platform="devbox",
                endpoint="https://devbox.example.com", api_key="sk-test")
    body.update(overrides)
    return sp.ProviderCreateBody(**body)


@pytest.mark.parametrize("endpoint,code", [
    ("http://devbox.example.com", "endpoint_scheme_not_allowed"),
    ("ftp://devbox.example.com", "endpoint_scheme_not_allowed"),
    ("devbox.example.com", "endpoint_scheme_not_allowed"),
    ("https://127.0.0.1", "endpoint_private_network"),
    ("https://198.51.100.10:8443", "endpoint_private_network"),
    ("https://203.0.113.20", "endpoint_private_network"),
    ("https://169.254.169.254", "endpoint_private_network"),
])
def test_admin_create_rejects_unsafe_endpoint(endpoint, code):
    with pytest.raises(HTTPException) as exc:
        sp.admin_create_provider(_create_body(endpoint=endpoint),
                                 admin={"id": 1, "username": "tester"})
    assert exc.value.status_code == 400
    assert exc.value.detail["error_code"] == code


def test_admin_create_accepts_public_https_endpoint(monkeypatch):
    inserted = {}

    def _insert(c, **kwargs):
        inserted.update(kwargs)

    monkeypatch.setattr(sp._provider_repo, "insert_provider_config", _insert)
    monkeypatch.setattr("src.kernel.crypto.encrypt", lambda v: "enc:" + v)
    monkeypatch.setattr("src.domains.mgmt.public.requeue_provider_validation",
                        lambda *a, **k: None)
    monkeypatch.setattr("src.domains.mgmt.auth.audit.log_audit",
                        lambda *a, **k: None)

    out = sp.admin_create_provider(_create_body(), admin={"id": 1, "username": "tester"})
    assert out["endpoint"] == "https://devbox.example.com"
    assert inserted["endpoint"] == "https://devbox.example.com"


def _provider_configs():
    return [
        {"id": 1, "platform": "cubesandbox", "endpoint": "https://cube.example.com",
         "api_key": "k1"},
        {"id": 2, "platform": "cubesandbox", "endpoint": "https://198.51.100.10",
         "api_key": "k2"},
        {"id": 3, "platform": "devbox", "endpoint": "http://devbox.example.com",
         "api_key": "k3"},
        {"id": 4, "platform": "devbox", "endpoint": "ftp://devbox.example.com",
         "api_key": "k4"},
    ]


def test_worker_config_fetch_drops_unsafe_providers(caplog):
    caplog.set_level(logging.INFO)
    client = RuntimeClient.__new__(RuntimeClient)
    client._request = AsyncMock(return_value={"providers": _provider_configs()})

    configs = asyncio.run(client.get_provider_configs())

    assert set(configs) == {1}
    assert configs[1]["api_url"] == "https://cube.example.com"
    errors = [r.getMessage() for r in caplog.records
              if "[provider-endpoint]" in r.getMessage()]
    assert any("code=endpoint_private_network" in m for m in errors)
    assert any("code=endpoint_scheme_not_allowed" in m for m in errors)


def test_sandbox_manager_gate_rejects_unsafe_config(caplog):
    caplog.set_level(logging.INFO)
    from src.domains.runtime.agents.sandbox.errors import SandboxProviderUnavailable

    called = []

    def _factory(**kwargs):
        called.append(kwargs)
        return MagicMock()

    manager = SandboxManager(registry={"devbox": _factory,
                                       "bwrap": lambda **kw: MagicMock()})
    manager.set_provider_configs({
        7: {"platform": "devbox", "api_url": "https://198.51.100.10:8443",
            "api_key": "k"}})

    ctx = SandboxContext(provider_id=7, sandbox_provider="devbox")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("src.domains.runtime.agents.sandbox.detect.detect_capabilities",
                   lambda *a, **k: {"bwrap_available": True})
        # endpoint 被拒 = 独立 fail-closed：不构造 provider，也不回落本地 bwrap
        with pytest.raises(SandboxProviderUnavailable) as exc:
            manager._select_provider_from_context(ctx, "devbox")

    assert exc.value.code == "provider_unavailable"
    assert exc.value.reason == "endpoint_rejected:endpoint_private_network"
    assert exc.value.endpoint_code == "endpoint_private_network"
    # 消息不回显 endpoint（可能带 userinfo/凭据）
    assert "198.51.100.10" not in str(exc.value)
    assert called == []
    assert any("stage=sandbox-manager" in r.getMessage()
               and "code=endpoint_private_network" in r.getMessage()
               for r in caplog.records)


def test_sandbox_manager_gate_accepts_public_https():
    mock_provider = MagicMock()
    mock_provider.is_configured.return_value = True
    mock_provider.health.return_value = MagicMock(healthy=True)
    received = {}

    def _factory(**kwargs):
        received.update(kwargs)
        return mock_provider

    manager = SandboxManager(registry={"devbox": _factory})
    manager.set_provider_configs({
        8: {"platform": "devbox", "api_url": "https://devbox.example.com", "api_key": "k"}})

    ctx = SandboxContext(provider_id=8, sandbox_provider="devbox", template_id="tpl-1")
    provider, template_id = manager._select_provider_from_context(ctx, "devbox")

    assert provider is mock_provider
    assert template_id == "tpl-1"
    assert received["config"]["api_url"] == "https://devbox.example.com"


def test_guard_error_message_never_contains_key():
    with pytest.raises(HTTPException) as exc:
        sp._validated_provider_endpoint("https://sk-live-secret@203.0.113.20")
    detail = exc.value.detail
    assert detail["error_code"] == "endpoint_userinfo_not_allowed"
    assert "sk-live-secret" not in str(detail)
