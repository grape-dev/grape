"""沙箱 provider fail-closed + set_llm_env 鸭子判定（E2E 现场缺陷回归）。

缺陷 1（安全核心）：任务带 provider 锚（provider_id / platform / sandbox_provider）
时，云 provider 不可用（未注册 / 未配置 / health 失败 / endpoint 被守卫拒绝）曾静默
回落 worker 本机 bwrap —— 隔离、egress 策略与配额全部失效。现在必须 fail-closed
抛 ``SandboxProviderUnavailable(code=provider_unavailable)``；只有「任务本身无
provider」（本地任务）才允许 bwrap。

缺陷 2（防御）：``manager.prepare`` 曾无条件调用 ``sandbox.set_llm_env``，而
Sandbox Protocol 不声明该方法（仅云沙箱实现），bwrap 回落路径会 AttributeError。
现在鸭子判定 callable 才调用，否则 debug 跳过。
"""
from __future__ import annotations

import logging
import types
from unittest.mock import MagicMock

import pytest

from src.domains.runtime.agents.sandbox.errors import SandboxProviderUnavailable
from src.domains.runtime.agents.sandbox.manager import SandboxManager
from src.domains.runtime.agents.sandbox.sandbox_context import SandboxContext
from src.domains.runtime.agents.sandbox.types import SandboxMode

_DETECT = "src.domains.runtime.agents.sandbox.detect.detect_capabilities"


def _cloud_provider(*, configured=True, healthy=True, available=True) -> MagicMock:
    """云 provider 桩：同时声明 is_configured/health（云路径）与 is_available。"""
    provider = MagicMock()
    provider.is_configured.return_value = configured
    provider.health.return_value = MagicMock(healthy=healthy)
    provider.is_available.return_value = available
    return provider


def _factory(provider=None, calls: list | None = None):
    def _make(**kwargs):
        if calls is not None:
            calls.append(kwargs)
        return provider if provider is not None else MagicMock()
    return _make


class _RecordingAudit:
    def __init__(self) -> None:
        self.events: list = []

    def log(self, event) -> None:
        self.events.append(event)


# ---------------------------------------------------------------------------
# 缺陷 1a：云任务 + provider health 失败 -> provider_unavailable（不再返回 bwrap）
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("configured,healthy,reason", [
    (True, False, "health_failed"),
    (False, False, "not_configured"),
])
def test_cloud_task_health_failure_fails_closed(monkeypatch, caplog, configured, healthy, reason):
    caplog.set_level(logging.INFO)
    bwrap_calls: list = []
    audit = _RecordingAudit()
    provider = _cloud_provider(configured=configured, healthy=healthy)
    mgr = SandboxManager(
        audit=audit,
        registry={
            "devbox": _factory(provider),
            "bwrap": _factory(MagicMock(name="bwrap-sandbox"), bwrap_calls),
        },
    )
    mgr.set_provider_configs({5: {
        "platform": "devbox",
        "api_url": "https://devbox.example.com",
        "api_key": "sk-live-secret",
    }})
    ctx = SandboxContext(task_id="t-cloud-1", provider_id=5,
                         platform="devbox", sandbox_provider="devbox")
    monkeypatch.setattr(_DETECT, lambda *a, **k: {"bwrap_available": True})

    with pytest.raises(SandboxProviderUnavailable) as exc:
        mgr._select_provider_from_context(ctx, "hermes")

    err = exc.value
    assert err.code == "provider_unavailable"
    assert err.provider_id == "5"
    assert err.platform == "devbox"
    assert err.reason == reason
    # 不泄露密钥/endpoint；消息可读且带 provider/reason
    assert "sk-live-secret" not in str(err)
    assert "devbox.example.com" not in str(err)
    assert "provider_id=5" in str(err) and f"reason={reason}" in str(err)
    # 绝不回落本机 bwrap
    assert bwrap_calls == []
    # 日志 + 审计各留一条 deny 痕迹
    assert any("[provider-unavailable]" in r.getMessage() and f"reason={reason}" in r.getMessage()
               for r in caplog.records)
    assert len(audit.events) == 1
    assert audit.events[0].outcome == "deny"
    assert audit.events[0].detail["reason"] == "provider_unavailable"


# ---------------------------------------------------------------------------
# 缺陷 1b：云任务 + provider 不在 registry -> 同样 fail-closed
# ---------------------------------------------------------------------------

def test_cloud_task_provider_missing_from_registry_fails_closed(monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    bwrap_calls: list = []
    mgr = SandboxManager(registry={
        "bwrap": _factory(MagicMock(name="bwrap-sandbox"), bwrap_calls),
    })
    ctx = SandboxContext(task_id="t-cloud-2", provider_id=9, platform="cubesandbox")
    monkeypatch.setattr(_DETECT, lambda *a, **k: {"bwrap_available": True})

    with pytest.raises(SandboxProviderUnavailable) as exc:
        mgr._select_provider_from_context(ctx, "hermes")

    err = exc.value
    assert err.code == "provider_unavailable"
    assert err.reason == "not_in_registry"
    assert err.provider_id == "9"
    assert err.platform == "cubesandbox"
    assert bwrap_calls == []
    assert any("fail-closed" in r.getMessage() and "not_in_registry" in r.getMessage()
               for r in caplog.records)


# ---------------------------------------------------------------------------
# 缺陷 1c：本地任务（无 provider/platform）-> 仍然返回 bwrap
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("ctx_kwargs", [
    {},
    {"platform": "bwrap"},
    {"platform": "local"},
    {"sandbox_provider": "bwrap"},
])
def test_local_task_still_uses_bwrap(monkeypatch, ctx_kwargs):
    bwrap_provider = MagicMock(name="bwrap-provider")
    bwrap_calls: list = []
    mgr = SandboxManager(registry={
        "bwrap": _factory(bwrap_provider, bwrap_calls),
    })
    ctx = SandboxContext(task_id="t-local", **ctx_kwargs)
    monkeypatch.setattr(_DETECT, lambda *a, **k: {"bwrap_available": True})

    provider, template_id = mgr._select_provider_from_context(ctx, "hermes")

    assert provider is bwrap_provider
    assert template_id == ""
    assert len(bwrap_calls) == 1


# ---------------------------------------------------------------------------
# 缺陷 2：set_llm_env —— 云沙箱调用一次；bwrap 不抛异常且不调用
# ---------------------------------------------------------------------------

class _FakeConfigSync:
    def get(self, key: str) -> str:
        return "on" if key == "agent_sandbox" else "required"

    def get_engine_sandbox(self, engine_type: str) -> str:
        return "on"


def _patch_prepare_env(monkeypatch, mgr: SandboxManager) -> None:
    """隔离 prepare 的全局配置依赖（不读环境/远端配置）。"""
    monkeypatch.setattr(
        "src.domains.runtime.agents.sandbox.config_sync.get_config_sync",
        lambda: _FakeConfigSync())
    monkeypatch.setattr(mgr, "get_sandbox_mode",
                        lambda *a, **k: SandboxMode.REQUIRED)


def test_prepare_calls_set_llm_env_once_for_cloud_sandbox(monkeypatch):
    llm_calls: list = []

    class _CloudSandbox:
        def set_llm_env(self, env: dict) -> None:
            llm_calls.append(dict(env))

    sandbox = _CloudSandbox()
    provider = _cloud_provider()
    provider.create_sandbox.return_value = sandbox
    mgr = SandboxManager(registry={"devbox": _factory(provider)})
    mgr.set_provider_configs({5: {
        "platform": "devbox", "api_url": "https://devbox.example.com"}})
    _patch_prepare_env(monkeypatch, mgr)
    ctx = SandboxContext(task_id="t-llm-1", provider_id=5, platform="devbox",
                         sandbox_provider="devbox", engine_type="hermes")

    out = mgr.prepare("hermes", "", ctx, llm_env={"A": "1"})

    assert out is sandbox
    assert llm_calls == [{"A": "1"}]
    assert provider.create_sandbox.call_count == 1


def test_prepare_skips_set_llm_env_for_bwrap(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    sandbox = types.SimpleNamespace()  # bwrap 形态：没有 set_llm_env
    provider = _cloud_provider()
    provider.create_sandbox.return_value = sandbox
    mgr = SandboxManager(registry={"bwrap": _factory(provider)})
    _patch_prepare_env(monkeypatch, mgr)
    monkeypatch.setattr(_DETECT, lambda *a, **k: {"bwrap_available": True})
    ctx = SandboxContext(task_id="t-llm-2", engine_type="hermes")

    out = mgr.prepare("hermes", "", ctx, llm_env={"A": "1"})  # 不抛 AttributeError

    assert out is sandbox
    assert not hasattr(out, "set_llm_env")
    assert provider.create_sandbox.call_count == 1
    assert any("has no set_llm_env" in r.getMessage() for r in caplog.records)