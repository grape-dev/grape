"""Issue #5124 桶1：主控端点能力前置校验（缺失能力 4xx 且未发出平台请求）。

基线口径（行为冻结，与基线一致）：
- 模板扫描端点 ``POST /settings/sandbox-providers/{id}/scan-templates`` 在调用
  adapter 之前做能力判定；不支持的平台直接 4xx，且传输层零调用（不触达真实平台）。
- 能力具备时放行到 adapter.list_templates（传输层调用恰好一次）。

不引入真实环境/网络/SDK：adapter 用内存 fake，传输层只记录调用次数。

注意同步点：本文件源码顺序守卫硬断言 settings.py 存在
`if not hasattr(adapter, "list_templates")`，scripts/sandbox_manifest_drift.py 的
`_SCATTER_WHITELIST` 也冻结同一处 hasattr；桶 2 改为按 MANIFEST.capabilities
判定时须同步更新本断言与该白名单条目。
"""
from __future__ import annotations

import os
import sys
from contextlib import contextmanager

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import src.domains.mgmt.routes.settings as settings_routes  # noqa: E402


class _Transport:
    def __init__(self):
        self.calls = 0

    def scan(self):
        self.calls += 1
        return None


class _NoCapabilityAdapter:
    """MANIFEST 未声明 list_templates 且未实现该方法。"""

    platform = "fakeless"
    MANIFEST = {
        "platform": "fakeless",
        "display_name": "FakeLess",
        "capabilities": ["create", "kill", "exec"],
        "config_schema": None,
        "sdk": {"package": "fake", "lazy": True},
        "priority": 100,
        "min_worker_version": "",
    }

    def __init__(self):
        self.transport = _Transport()


class _CapableAdapter:
    """MANIFEST 声明 list_templates 且实现方法（经传输层）。"""

    platform = "fakecap"
    MANIFEST = {
        "platform": "fakecap",
        "display_name": "FakeCap",
        "capabilities": ["create", "kill", "exec", "list_templates"],
        "config_schema": None,
        "sdk": {"package": "fake", "lazy": True},
        "priority": 100,
        "min_worker_version": "",
    }

    def __init__(self):
        self.transport = _Transport()

    def list_templates(self, config):
        return self.transport.scan()


class _Cursor:
    def execute(self, *_args, **_kwargs):
        return None

    def fetchone(self):
        return ("fake", "cred-1")


class _DB:
    def cursor(self):
        return _Cursor()


@contextmanager
def _lock():
    yield


def _patch_common(monkeypatch, adapter):
    from src.kernel import session_manager

    monkeypatch.setattr(session_manager, "db", _DB())
    monkeypatch.setattr(session_manager, "db_lock", _lock())
    monkeypatch.setattr(settings_routes, "_sb_cred_report_owner", lambda *_a, **_k: True)
    monkeypatch.setattr(
        settings_routes, "_provider_config_from_db",
        lambda *_a, **_k: {"api_url": "http://fake.invalid", "endpoint": "http://fake.invalid"})

    import src.domains.runtime.public as runtime_public
    monkeypatch.setattr(runtime_public, "get_adapter", lambda _platform: adapter)


def test_missing_capability_endpoint_4xx_and_zero_platform_calls(monkeypatch):
    """缺失能力 → 4xx 拒绝，且未发出任何平台请求。"""
    from fastapi import HTTPException

    adapter = _NoCapabilityAdapter()
    _patch_common(monkeypatch, adapter)

    with pytest.raises(HTTPException) as ei:
        settings_routes.scan_sandbox_templates("provider-1", user={})

    assert ei.value.status_code == 400
    assert "不支持模板扫描" in str(ei.value.detail)
    assert adapter.transport.calls == 0, "能力缺失时仍发出了平台请求"


def test_capable_endpoint_reaches_adapter(monkeypatch):
    """能力具备 → 放行到 adapter.list_templates（传输层恰好一次）。"""
    from fastapi import HTTPException

    adapter = _CapableAdapter()
    _patch_common(monkeypatch, adapter)

    # adapter 返回 None（平台未安装 SDK）→ 端点 400，但已证明越过能力闸门
    # 且真实发出一次平台请求。
    with pytest.raises(HTTPException) as ei:
        settings_routes.scan_sandbox_templates("provider-1", user={})

    assert ei.value.status_code == 400
    assert adapter.transport.calls == 1, "能力具备时未发出平台请求"


def test_capability_gate_precedes_platform_request():
    """源码顺序守卫：能力判定必须在 adapter.list_templates 调用之前。"""
    import inspect

    src = inspect.getsource(settings_routes.scan_sandbox_templates)
    gate = src.find('if not hasattr(adapter, "list_templates")')
    call = src.find("adapter.list_templates(")
    assert gate != -1, "端点缺少能力前置判定"
    assert call != -1, "端点未调用 adapter.list_templates"
    assert gate < call, "能力判定晚于平台请求（点击后才 400 的回潮）"
