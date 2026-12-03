"""Issue #5518 — 无代码插件生成向导：convert 内核 + 薄端点（TDD 竖切片）。

Seam（公开接口，用户可见行为）：
- `compat.project_a1_manifest(manifest, adapter=...)` → A1 `plugin.json`
  （由 B1 `capabilities.tools` 机械投影，schema 自检失败即抛）
- `openapi_converter.convert_openapi_to_plugin(...)`：同一 `PluginPackage` 同时产出
  B1 `manifest.json` 与 A1 `plugin.json`（双清单一致性）
- `source_fetch.fetch_text/post_json_rpc`：SSRF 门禁 + 超时 + 2MB 上限 + 仅文本解析
- `mcp_converter` / `skill_converter`：MCP 地址 / SKILL.md → 插件包
- `POST /api/plugin-market/convert`：纯预览（不入库、不落盘），三源 + 结构化错误
"""
import json
import os

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ["DEVOPS_DB_PATH"] = os.path.join(ROOT, "data", "test_sessions.db")
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"

import pytest

from src.domains.mgmt.plugin_market import compat
from src.domains.mgmt.plugin_market.manifest import ManifestValidationError
from src.domains.mgmt.plugin_market.openapi_converter import convert_openapi_to_plugin
from src.domains.mgmt.plugin_market.package import verify_package
from src.domains.mgmt.plugin_market.validator import SEVERITY_ERROR, check_schema

A1_ENGINES = ["opencode", "codearts", "hermes", "codex", "dsh", "hwcloud"]


def _openapi_doc(servers=None):
    return {
        "openapi": "3.0.3",
        "info": {
            "title": "Weather API",
            "version": "1.2.3",
            "description": "天气预报接口",
            "contact": {"url": "https://weather.example.com"},
        },
        "servers": servers if servers is not None else [{"url": "https://api.weather.example.com/v1"}],
        "components": {
            "securitySchemes": {
                "apiKey": {"type": "apiKey", "in": "header", "name": "X-API-Key"}
            }
        },
        "paths": {
            "/weather/{city}": {
                "get": {
                    "operationId": "getWeather",
                    "summary": "查询天气",
                    "tags": ["weather"],
                }
            },
            "/cities": {
                "post": {"operationId": "listCities", "summary": "城市清单", "tags": ["weather"]}
            },
        },
    }


def _a1_errors(plugin_json):
    return [e for e in check_schema(plugin_json) if e.severity == SEVERITY_ERROR]


def _tool_names(manifest):
    return [t.get("name") for t in (manifest.get("capabilities") or {}).get("tools") or []]


# ── 切片 1：A1 机械投影 + OpenAPI 双清单一致性 ────────────────────────────────


def test_openapi_package_emits_a1_projected_from_capabilities():
    """A1 由 capabilities.tools 机械投影：命令名逐条对应、adapter 为 https http 面。"""
    package = convert_openapi_to_plugin(_openapi_doc(), name="weather-api", author="tester")
    a1 = package.plugin_json

    assert _a1_errors(a1) == [], f"A1 必须过 plugin.schema.json: {_a1_errors(a1)}"
    assert a1["name"] == "weather-api"
    assert a1["version"] == "1.2.3"
    assert a1["adapters"][0]["transport"] == "http"
    assert a1["adapters"][0]["url"] == "https://api.weather.example.com/v1"
    assert a1["adapters"][0]["compat"]["engines"] == A1_ENGINES
    assert [c["name"] for c in a1["commands"]] == ["getweather", "listcities"]
    for command in a1["commands"]:
        assert command["adapters"] == [a1["adapters"][0]["id"]]
        assert command["description"]


def test_openapi_b1_and_a1_stay_consistent():
    """双清单一致：B1 entry/capabilities 与 A1 的机械派生口径一致（compat 派生对拍）。"""
    package = convert_openapi_to_plugin(_openapi_doc(), name="weather-api")
    derived = compat.derive_market_manifest(package.plugin_json)

    assert package.manifest["entry"] == derived["entry"]
    # B1 capabilities.tools 为能力面明细，A1 commands 是它的名字投影（逐条 1:1、按 A1 口径归一化）
    assert [c["name"] for c in package.plugin_json["commands"]] == [
        compat.normalize_command_name(n) for n in _tool_names(package.manifest)]
    assert package.manifest["capabilities"]["tools"][0]["description"] == "查询天气"


def test_generated_package_contains_both_manifests():
    """包内同时落 B1 manifest.json 与 A1 plugin.json，且包自检零错误。"""
    package = convert_openapi_to_plugin(_openapi_doc(), name="weather-api")
    assert json.loads(package.files["plugin.json"]) == package.plugin_json
    assert json.loads(package.files["manifest.json"]) == package.manifest
    assert verify_package(package) == []


def test_openapi_without_https_endpoint_is_rejected_structurally():
    """A1 schema 只允许 https 远端端点：非 https / 无 servers → 结构化错误（不产坏清单）。"""
    for servers in ([], [{"url": "http://api.example.com/v1"}], [{"url": "/v1"}]):
        with pytest.raises(ManifestValidationError) as exc:
            convert_openapi_to_plugin(_openapi_doc(servers=servers), name="weather-api")
        assert any("base_url" in e for e in exc.value.errors), exc.value.errors