from __future__ import annotations

import json
import re

from src.domains.mgmt.plugin_market import source_fetch
from src.domains.mgmt.plugin_market.compat import (
    A1_MAX_COMMANDS,
    A1_MCP_ENGINES,
    HTTPS_ENDPOINT_RE,
    PluginGenerationError,
    derive_market_manifest,
    network_host,
    normalize_plugin_name,
    normalize_version,
    project_a1_manifest,
    source_error,
)
from src.domains.mgmt.plugin_market.manifest import DEFAULT_CATEGORY, build_manifest
from src.domains.mgmt.plugin_market.openapi_converter import PluginPackage

_MCP_TOOLS_LIST_REQUEST = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}


def discover_tools(url: str, *, poster=None, timeout: float = source_fetch.DEFAULT_TIMEOUT) -> list:
    poster = poster or source_fetch.post_json
    body = poster(url, dict(_MCP_TOOLS_LIST_REQUEST), timeout=timeout)
    if not isinstance(body, dict):
        raise PluginGenerationError([source_error(
            "mcp.protocol", "MCP tools/list 响应不是 JSON 对象",
            "确认地址是 MCP Streamable HTTP 端点（POST JSON-RPC tools/list 可达）",
            check="probe")])
    if body.get("error"):
        raise PluginGenerationError([source_error(
            "mcp.rpc_error",
            f"MCP tools/list 返回 JSON-RPC 错误: {body.get('error')}",
            "确认端点已完成 MCP 初始化（initialize）并支持 tools/list", check="probe")])
    result = body.get("result")
    if not isinstance(result, dict):
        raise PluginGenerationError([source_error(
            "mcp.protocol",
            "MCP tools/list 响应缺少 result（非 JSON-RPC 2.0 响应）",
            "确认地址是 MCP Streamable HTTP 端点（POST JSON-RPC tools/list 可达）",
            check="probe")])
    tools: list = []
    for item in result.get("tools") or []:
        name = item.get("name") if isinstance(item, dict) else None
        if isinstance(name, str) and name.strip():
            tools.append(name.strip())
    return tools


def _capability_md(manifest: dict, plugin_json: dict) -> str:
    adapter = (plugin_json.get("adapters") or [{}])[0]
    lines = [
        f"# {manifest['display_name']} 能力面分析",
        "",
        f"- 来源：MCP Server（{adapter.get('url', '')}）",
        f"- adapter：`{adapter.get('id', '')}`（transport={adapter.get('transport', '')}）",
        f"- 引擎：{', '.join((adapter.get('compat') or {}).get('engines') or [])}",
        f"- 命令数：{len(plugin_json.get('commands') or [])}",
        "",
        "## 命令清单（MCP 工具面）",
        "",
        "| 命令 | 说明 | 适配器 |",
        "|------|------|--------|",
    ]
    for command in plugin_json.get("commands") or []:
        desc = (command.get("description") or "-").replace("|", "\\|")
        lines.append(f"| `{command['name']}` | {desc} | {', '.join(command.get('adapters') or [])} |")
    lines += [
        "",
        "## 凭据",
        "",
        "当前未声明凭据（MCP 端点自述无需鉴权）。若对端要求 token，"
        "上架后在插件详情页的凭据库补齐，并按 mcp-remote 的 header 注入位配置。",
    ]
    return "\n".join(lines) + "\n"


def convert_mcp_to_plugin(
    url: str,
    name: str,
    author: str = "",
    category: str = DEFAULT_CATEGORY,
    display_name: str | None = None,
    description: str = "",
    tools: list | None = None,
    poster=None,
    version: str = "0.0.1",
) -> PluginPackage:
    if not HTTPS_ENDPOINT_RE.match(str(url or "")):
        raise PluginGenerationError([source_error(
            "mcp.url_scheme",
            f"MCP 地址需为绝对 https 端点（清单 schema 仅允许 https），实际: {url or '缺失'}",
            "填写 https:// 开头的 MCP Server 地址（如 https://mcp.example.com/tools）",
        )])

    warnings: list = []
    discovered = tools
    if discovered is None:
        discovered = discover_tools(url, poster=poster)
        if not discovered:
            warnings.append(source_error(
                "mcp.no_tools",
                "对端未返回 tools/list 工具清单，已回落为单命令（可在预览中勾选/改名）",
                "确认 MCP Server 已完成 initialize 且暴露 tools/list；也可在预览里改用命令名",
            ))

    plugin_name = normalize_plugin_name(name)
    _version = normalize_version(version)
    tool_names = (list(discovered or []) or [plugin_name])[:A1_MAX_COMMANDS]
    manifest = build_manifest(
        name=plugin_name,
        version=_version,
        display_name=display_name or name or plugin_name,
        description=description or f"MCP Server 插件（{url}）",
        author=author,
        category=category,
        source={"type": "mcp_registry", "ref": str(url)},
        auth={"required": False, "notes": ""},
        entry={"kind": "mcp_http", "url": str(url)},
        capabilities={"tools": [{"name": t, "description": ""} for t in tool_names]},
    )

    host = network_host(url)
    plugin_json = project_a1_manifest(
        manifest,
        adapter={
            "id": "mcp-remote",
            "transport": "mcp-remote",
            "url": str(url),
            "compat": {"engines": list(A1_MCP_ENGINES)},
        },
        permissions={"network": [host]} if host else None,
    )

    package = PluginPackage(
        manifest=manifest,
        plugin_json=plugin_json,
        files={
            "manifest.json": _dump(manifest),
            "plugin.json": _dump(plugin_json),
            "CAPABILITY.md": _capability_md(manifest, plugin_json),
        },
        warnings=warnings,
    )
    derived = derive_market_manifest(plugin_json)
    if derived.get("entry") != manifest.get("entry"):
        raise PluginGenerationError([source_error(
            "mcp.entry_mismatch",
            f"MCP 插件 entry 与 A1 派生口径不一致: {manifest.get('entry')} vs {derived.get('entry')}",
            "报告该问题（生成器双清单一致性缺陷），勿手工改清单绕过 L0",
        )])
    if str(derived.get("version") or "") != str(manifest.get("version") or ""):
        raise PluginGenerationError([source_error(
            "mcp.version_mismatch",
            f"MCP 插件 version 与 A1 派生口径不一致: {manifest.get('version')} vs {derived.get('version')}",
            "报告该问题（生成器双清单一致性缺陷），勿手工改清单绕过 L0",
        )])
    _tools_declared = len((manifest.get("capabilities") or {}).get("tools") or [])
    _tools_derived = len((derived.get("capabilities") or {}).get("tools") or [])
    if _tools_declared != _tools_derived:
        raise PluginGenerationError([source_error(
            "mcp.tools_mismatch",
            f"MCP 插件 capabilities.tools 数量与 A1 派生口径不一致: "
            f"{_tools_declared} vs {_tools_derived}",
            "报告该问题（生成器双清单一致性缺陷），勿手工改清单绕过 L0",
        )])
    return package


def _dump(data: dict) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2) + "\n"
