from __future__ import annotations

import re

from src.domains.mgmt.plugin_market.manifest import (
    DEFAULT_CATEGORY,
    KNOWN_CATEGORIES,
    ManifestValidationError,
    build_manifest,
)
from src.domains.mgmt.plugin_market.validator import SEVERITY_ERROR, check_schema

A1_CATEGORY_ALIASES = {
    "product-integration": "other",
    "product_integration": "other",
    "productintegration": "other",
    "integration": "other",
    "api-integration": "other",
    "third-party": "other",
    "dev-tools": "dev-tools",
    "dev-tool": "dev-tools",
    "development": "dev-tools",
    "developer-tools": "dev-tools",
    "deploy-ops": "deploy-ops",
    "deploy": "deploy-ops",
    "ops": "deploy-ops",
    "operations": "deploy-ops",
    "testing": "testing",
    "test": "testing",
    "qa": "testing",
    "data-processing": "data-processing",
    "data": "data-processing",
    "data-analysis": "data-processing",
    "collaboration": "collaboration",
    "collab": "collaboration",
    "communication": "collaboration",
    "other": "other",
    "misc": "other",
}


def validate_a1_manifest(plugin_json) -> None:
    errors = [e for e in check_schema(plugin_json) if e.severity == "error"]
    if errors:
        raise ManifestValidationError(
            [f"{e.path}: {e.reason}" for e in errors])


def map_category(value: object) -> str:
    text = str(value or "").strip().lower()
    if not text:
        return DEFAULT_CATEGORY
    if text in KNOWN_CATEGORIES:
        return text
    return A1_CATEGORY_ALIASES.get(text, DEFAULT_CATEGORY)


def derive_entry(adapters: object) -> dict | None:
    for adapter in adapters or []:
        if not isinstance(adapter, dict):
            continue
        transport = str(adapter.get("transport") or "").strip().lower()
        url = adapter.get("url")
        command = adapter.get("command")
        if transport == "http" and isinstance(url, str) and url.strip():
            return {"kind": "rest", "base_url": url.strip()}
        if transport == "mcp-remote" and isinstance(url, str) and url.strip():
            return {"kind": "mcp_http", "url": url.strip()}
        if transport == "mcp-stdio" and isinstance(command, str) and command.strip():
            return {"kind": "mcp_stdio", "command": command.strip()}
    return None


def derive_tools(commands: object) -> list:
    tools: list[str] = []
    for command in commands or []:
        name = ""
        if isinstance(command, dict):
            name = str(command.get("name") or "").strip()
        elif isinstance(command, str):
            name = command.strip()
        if name and name not in tools:
            tools.append(name)
    return tools


def derive_market_manifest(plugin_json: dict) -> dict:
    if not isinstance(plugin_json, dict):
        raise ManifestValidationError(["plugin.json: 必须是 JSON 对象"])
    validate_a1_manifest(plugin_json)

    name = str(plugin_json.get("name") or "").strip()
    return build_manifest(
        name=name,
        version=str(plugin_json.get("version") or "").strip(),
        display_name=name,
        author="",
        description=str(plugin_json.get("description") or "").strip(),
        category=map_category(plugin_json.get("category")),
        entry=derive_entry(plugin_json.get("adapters")),
        capabilities={"tools": derive_tools(plugin_json.get("commands"))},
    )


A1_FULL_ENGINES = ("opencode", "codearts", "hermes", "codex", "dsh", "hwcloud")
A1_MCP_ENGINES = ("codex",)

A1_FIRST_VERSION = "0.0.1"
A1_DEFAULT_NAME = "generated-plugin"
A1_DEFAULT_COMMAND = "run"
A1_MAX_COMMANDS = 128
A1_MAX_DESCRIPTION = 2000
A1_MAX_COMMAND_DESCRIPTION = 1000

_PLUGIN_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
_COMMAND_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,62}$")
_SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+(-[0-9A-Za-z.-]+)?(\+[0-9A-Za-z.-]+)?$")

HTTPS_ENDPOINT_RE = re.compile(r"^https://[A-Za-z0-9.:/_%~#?=&+\-@\[\]]+$")
_NETWORK_DOMAIN_RE = re.compile(
    r"^(\*\.)?[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$")


def normalize_plugin_name(raw, fallback: str = A1_DEFAULT_NAME) -> str:
    text = re.sub(r"[^a-z0-9-]+", "-", str(raw or "").strip().lower())
    text = re.sub(r"-{2,}", "-", text).strip("-")[:63]
    return text if _PLUGIN_NAME_RE.match(text) else fallback


def normalize_command_name(raw, fallback: str = A1_DEFAULT_COMMAND) -> str:
    text = re.sub(r"[^a-z0-9_.-]+", "_", str(raw or "").strip().lower())
    text = re.sub(r"_{2,}", "_", text).strip("_.-")[:63]
    return text if _COMMAND_NAME_RE.match(text) else fallback


def normalize_version(raw, fallback: str = A1_FIRST_VERSION) -> str:
    text = str(raw or "").strip()
    return text if _SEMVER_RE.match(text) else fallback


def network_host(url: str) -> str:
    host = str(url or "").split("://", 1)[-1].split("/")[0].split("@")[-1]
    host = host.split(":", 1)[0].strip().lower()
    return host if _NETWORK_DOMAIN_RE.match(host) else ""


def _command_entries(tools, adapter_id: str, fallback: str) -> list:
    commands: list = []
    seen: set = set()
    for tool in tools or []:
        if isinstance(tool, dict):
            raw_name = tool.get("name")
            description = tool.get("description") or tool.get("summary") or ""
        else:
            raw_name, description = tool, ""
        name = normalize_command_name(raw_name, fallback=fallback)
        if name in seen:
            suffix = 2
            while f"{name}_{suffix}" in seen:
                suffix += 1
            name = f"{name}_{suffix}"
        seen.add(name)
        commands.append({
            "name": name,
            "description": str(description or "")[:A1_MAX_COMMAND_DESCRIPTION],
            "adapters": [adapter_id],
        })
        if len(commands) >= A1_MAX_COMMANDS:
            break
    return commands


def project_a1_manifest(
    manifest: dict,
    *,
    adapter: dict,
    tools=None,
    permissions: dict | None = None,
    bundled_skills: list | None = None,
    credentials: dict | None = None,
) -> dict:
    if not isinstance(manifest, dict):
        raise ManifestValidationError(["(root): 能力面 manifest 必须是对象"])
    if not isinstance(adapter, dict) or not adapter.get("id") or not adapter.get("transport"):
        raise ManifestValidationError(["adapters[0]: 生成器必须提供含 id/transport 的 adapter"])

    tools_list = tools if tools is not None else list(
        (manifest.get("capabilities") or {}).get("tools") or [])
    commands = _command_entries(tools_list, str(adapter["id"]), A1_DEFAULT_COMMAND)
    if not commands:
        raise ManifestValidationError(
            ["commands: 能力面为空（capabilities.tools 无条目），无法生成 A1 命令面"])

    plugin_json: dict = {
        "name": normalize_plugin_name(manifest.get("name")),
        "version": normalize_version(manifest.get("version")),
        "description": str(manifest.get("description") or "")[:A1_MAX_DESCRIPTION],
        "adapters": [dict(adapter)],
        "commands": commands,
    }
    if permissions:
        plugin_json["permissions"] = dict(permissions)
    if bundled_skills:
        plugin_json["bundled_skills"] = list(bundled_skills)
    if credentials:
        plugin_json["credentials"] = dict(credentials)

    errors = [e for e in check_schema(plugin_json) if e.severity == SEVERITY_ERROR]
    if errors:
        raise ManifestValidationError([f"{e.path}: {e.reason}" for e in errors])
    return plugin_json



class PluginGenerationError(Exception):

    def __init__(self, errors):
        self.errors = [e for e in errors if e is not None]
        super().__init__("; ".join(e.reason for e in self.errors))


def source_error(code: str, reason: str, hint: str, *, check: str = "source",
                 path: str = "source") -> "object":
    from src.domains.mgmt.plugin_market.validator import ValidationError

    return ValidationError(check=check, code=code, path=path, reason=reason, hint=hint)
