"""L0：MANIFEST 必填字段/值域校验 + capability ↔ 契约用例双向对照。

纯文件/纯内存，CI 恒跑、零环境依赖、恒不许 skip。
- 新 adapter 漏 MANIFEST 字段/值域非法 → 红；
- capability 声明了却没有契约用例 → 红；
- 契约用例存在但没有任何 adapter 声明 → 孤儿红。

断言锚定不变式（字段形状/能力语义），不锚定将被删除的具体字符串。
"""
from __future__ import annotations

import re

import pytest

from scripts.sandbox_manifest_drift import (
    ALLOWED_CAPABILITIES,
    _implementation_ok,
    _sandbox_class,
)

REQUIRED_FIELDS = (
    "platform",
    "display_name",
    "capabilities",
    "config_schema",
    "sdk",
    "priority",
    "min_worker_version",
)

CONFIG_FIELD_TYPES = frozenset({
    "url", "secret", "ip", "text", "textarea", "bool", "select", "number", "file",
})

_MIN_WORKER_VERSION_RE = re.compile(r"^(?:[a-z][a-z0-9]*-)?[0-9a-f]{7,40}$")


def validate_manifest(manifest, adapter) -> list[str]:
    """纯函数：返回 MANIFEST 校验错误列表（空列表 = 合法）。"""
    errors: list[str] = []
    if not isinstance(manifest, dict):
        return ["MANIFEST 必须是 dict（代码即 manifest，不做外部文件）"]

    for field in REQUIRED_FIELDS:
        if field not in manifest:
            errors.append(f"缺必填字段 {field!r}")

    platform = manifest.get("platform")
    if not isinstance(platform, str) or not platform:
        errors.append("platform 必须是非空字符串")
    elif getattr(adapter, "platform", None) != platform:
        errors.append(
            f"platform 与 adapter.platform 不一致: manifest={platform!r} "
            f"adapter={getattr(adapter, 'platform', None)!r}")

    display_name = manifest.get("display_name")
    if not isinstance(display_name, str) or not display_name:
        errors.append("display_name 必须是非空字符串")

    capabilities = manifest.get("capabilities")
    if not isinstance(capabilities, list) or not capabilities:
        errors.append("capabilities 必须是非空 list")
    else:
        if len(capabilities) != len(set(capabilities)):
            errors.append("capabilities 存在重复项")
        for cap in capabilities:
            if not isinstance(cap, str):
                errors.append(f"capabilities 项必须是字符串: {cap!r}")
            elif cap not in ALLOWED_CAPABILITIES:
                errors.append(f"capabilities 含未登记能力 {cap!r}")

    schema = manifest.get("config_schema")
    if schema is not None:
        if not isinstance(schema, dict):
            errors.append("config_schema 必须是 dict 或 None")
        else:
            for name, field in schema.items():
                if not isinstance(name, str) or not name:
                    errors.append("config_schema 字段名必须是非空字符串")
                    continue
                if not isinstance(field, dict):
                    errors.append(f"config_schema[{name!r}] 必须是 dict")
                    continue
                if field.get("type") not in CONFIG_FIELD_TYPES:
                    errors.append(
                        f"config_schema[{name!r}].type 非法: {field.get('type')!r}")

    sdk = manifest.get("sdk")
    if not isinstance(sdk, dict):
        errors.append("sdk 必须是 dict")
    else:
        if not isinstance(sdk.get("package"), str) or not sdk.get("package"):
            errors.append("sdk.package 必须是非空字符串")
        if not isinstance(sdk.get("lazy"), bool):
            errors.append("sdk.lazy 必须是 bool")

    priority = manifest.get("priority")
    if not isinstance(priority, int) or isinstance(priority, bool):
        errors.append("priority 必须是 int")
    elif getattr(adapter, "priority", None) != priority:
        errors.append(
            f"priority 与 adapter.priority 不一致: manifest={priority!r} "
            f"adapter={getattr(adapter, 'priority', None)!r}")

    min_version = manifest.get("min_worker_version")
    if not isinstance(min_version, str):
        errors.append("min_worker_version 必须是 str")
    elif min_version and not _MIN_WORKER_VERSION_RE.match(min_version):
        errors.append(f"min_worker_version 格式非法: {min_version!r}")

    return errors


def _valid(adapter, provider_cls, module, capability) -> bool:
    return _implementation_ok(capability, adapter, provider_cls, _sandbox_class(module))


CAPABILITY_CONTRACT_CASES: dict[str, object] = {
    "create": lambda a, p, m: callable(getattr(p, "create_sandbox", None)),
    "kill": lambda a, p, m: callable(getattr(p, "_do_kill_sandbox", None)),
    "exec": lambda a, p, m: _valid(a, p, m, "exec"),
    "pty": lambda a, p, m: _valid(a, p, m, "pty"),
    "file_io": lambda a, p, m: _valid(a, p, m, "file_io"),
    "list_templates": lambda a, p, m: callable(getattr(a, "list_templates", None)),
    "health_check": lambda a, p, m: callable(getattr(a, "health_check", None)),
    "egress_control": lambda a, p, m: _valid(a, p, m, "egress_control"),
    "probe_engines": lambda a, p, m: callable(getattr(a, "probe_engines", None)),
}


def test_contract_case_registry_covers_allowed_capabilities():
    """契约用例注册表必须与能力枚举同域（新增能力须同时补用例）。"""
    assert set(CAPABILITY_CONTRACT_CASES) == set(ALLOWED_CAPABILITIES)


def test_every_cloud_adapter_declares_valid_manifest(cloud_adapters):
    """每个云平台 adapter 的 MANIFEST 必填字段/值域合法；漏字段即红。"""
    assert cloud_adapters, "未发现任何云平台 adapter——发现链异常"
    errors: list[str] = []
    for adapter, _provider, _module in cloud_adapters:
        errors.extend(
            f"{getattr(adapter, 'platform', '?')}: {e}"
            for e in validate_manifest(getattr(adapter, "MANIFEST", None), adapter))
    assert errors == [], "MANIFEST 校验失败:\n" + "\n".join(errors)


def test_platform_names_unique(cloud_adapters):
    """platform 唯一——两个 adapter 抢同一平台名即红。"""
    names = [getattr(a, "platform", None) for a, _p, _m in cloud_adapters]
    dupes = sorted({n for n in names if names.count(n) > 1})
    assert dupes == [], f"platform 重复: {dupes}"


def test_declared_capabilities_have_contract_cases(cloud_adapters):
    """声明了能力却无契约用例 = 红（防「说了没落」）。"""
    missing = []
    for adapter, _p, _m in cloud_adapters:
        for cap in getattr(adapter, "MANIFEST", {}).get("capabilities", []):
            if cap not in CAPABILITY_CONTRACT_CASES:
                missing.append(f"{adapter.platform}:{cap}")
    assert missing == [], f"声明能力缺契约用例: {missing}"


def test_contract_case_orphans_are_red(cloud_adapters):
    """用例存在但无任何 adapter 声明 = 孤儿红（删除能力须同步删用例）。"""
    declared = set()
    for adapter, _p, _m in cloud_adapters:
        declared.update(getattr(adapter, "MANIFEST", {}).get("capabilities", []))
    orphans = sorted(set(CAPABILITY_CONTRACT_CASES) - declared)
    assert orphans == [], f"契约用例孤儿（未声明）: {orphans}"


def test_declared_capability_contract_cases_pass(cloud_adapters):
    """按 capabilities 逐项跑契约用例：声明了就必须真过对应实现面。"""
    failures = []
    for adapter, provider_cls, module in cloud_adapters:
        for cap in getattr(adapter, "MANIFEST", {}).get("capabilities", []):
            case = CAPABILITY_CONTRACT_CASES.get(cap)
            if case is None:
                continue
            if not case(adapter, provider_cls, module):
                failures.append(f"{adapter.platform}:{cap}")
    assert failures == [], f"能力契约未过: {failures}"


def test_manifest_validator_rejects_artificial_drift():
    """人为造漂移必红：缺字段/非法值域/类属性不一致都必须被校验函数捕获。"""

    class _FakeAdapter:
        platform = "fake"
        priority = 50

    good = {
        "platform": "fake",
        "display_name": "Fake",
        "capabilities": ["create"],
        "config_schema": None,
        "sdk": {"package": "fake-sdk", "lazy": True},
        "priority": 50,
        "min_worker_version": "h-38fa202918bc",
    }
    assert validate_manifest(good, _FakeAdapter()) == []

    missing = dict(good)
    missing.pop("sdk")
    assert any("sdk" in e for e in validate_manifest(missing, _FakeAdapter()))

    bad_caps = dict(good, capabilities=["create", "bogus"])
    assert any("bogus" in e for e in validate_manifest(bad_caps, _FakeAdapter()))

    bad_priority = dict(good, priority=1)
    assert any("priority" in e for e in validate_manifest(bad_priority, _FakeAdapter()))

    bad_schema = dict(good, config_schema={"endpoint": {"type": "bogus"}})
    assert any("config_schema" in e for e in validate_manifest(bad_schema, _FakeAdapter()))

    bad_version = dict(good, min_worker_version="not a version")
    assert any("min_worker_version" in e for e in validate_manifest(bad_version, _FakeAdapter()))
