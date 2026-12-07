"""三清单口径统一（Issue #5430）：A1 plugin.json → B1 manifest.json 机械派生。

背景：插件体系存在三套清单口径——A1 `plugin.json`（creator 权威产出，
`contracts/plugin.schema.json`）、B1 `manifest.json`（`POST /api/plugins/upload`
硬要求，缺失 400 `PLUGIN_MANIFEST_MISSING`）、C1 注册表口径（install 解析）。
creator 只产出 A1 时包无法上架。本模块提供**机械派生**（无人工判断、无外部依赖）：
zip 仅含 A1 plugin.json 时服务端据此生成 B1 manifest.json；两份同存时以显式
B1 为准（派生层不参与，见 routes.plugins._extract_plugin_package）。

派生前置：A1 清单必须先通过 `contracts/plugin.schema.json` 结构校验
（`validator.check_schema`，error 级别；warning 如 permissions.network 建议
不阻断）。不合规 A1（缺 version/name、含 schema 未声明字段等）一律
`ManifestValidationError` → 上传 400 `PLUGIN_JSON_INVALID`，不做静默补值
（QA 复审：缺 version 补 1.0.0 会掩盖非法 A1）。

映射规则：
- `name`/`version`/`description` 直映；`display_name` = name、`author` = ""
  ——A1 schema `additionalProperties=false`，不含这两个 B1 字段（市场卡片
  作者由上传者身份兜底）；
- `category`：A1 无 category 字段，派生落 B1 默认 `other`；若未来 A1 补充
  该字段，仍经 `map_category` 映射到六枚举 slug（未识别值退化 `other`）；
- `entry`：由首个可推导 adapter 推导——`http` → `rest` + `base_url`；
  `mcp-remote` → `mcp_http` + `url`；`mcp-stdio` → `mcp_stdio` + `command`；
  无可推导 adapter 时不下发 `entry`（B1 schema 中 entry 可选）；
- `capabilities.tools`：`commands[].name` 名列。

派生 B1 只是市场卡片/列表所需的最小投影：`credentials`/`adapters`/
`bundled_skills`/`permissions` 仍以包内 A1 plugin.json 为权威，市场详情
（`GET /api/plugins/by-id/{id}`）透出 `plugin_json` 原文，install 侧按 C1
口径从该 A1 透传 credentials/bundled_skills（见 registry.parse_plugin_manifest）。

反向投影（Issue #5518 无代码生成向导）：平台自己生成插件包时，
`project_a1_manifest` 把 B1 能力面（`capabilities.tools`）机械投影成 A1
plugin.json 并立刻过 schema 自检——生成器只产出**双清单一致**的包。
"""
from __future__ import annotations

import re

from src.domains.mgmt.plugin_market.manifest import (
    DEFAULT_CATEGORY,
    KNOWN_CATEGORIES,
    ManifestValidationError,
    build_manifest,
)
from src.domains.mgmt.plugin_market.validator import SEVERITY_ERROR, check_schema

# A1 category 值 → B1 六枚举 slug。产品集成类无对应 B1 品类，收敛到 other
# （List 非穷举；未识别值一律 other，派生不因未知分类失败）。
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
    """按 contracts/plugin.schema.json 校验 A1 清单，非法抛 ManifestValidationError。

    只拦 error 级别（warning 如「远端端点未声明 permissions.network」仅提示，
    与 L0 校验口径一致，不阻断上架）。
    """
    errors = [e for e in check_schema(plugin_json) if e.severity == "error"]
    if errors:
        raise ManifestValidationError(
            [f"{e.path}: {e.reason}" for e in errors])


def map_category(value: object) -> str:
    """A1 category → B1 分类 slug（未识别/缺失退化为 other）。"""
    text = str(value or "").strip().lower()
    if not text:
        return DEFAULT_CATEGORY
    if text in KNOWN_CATEGORIES:
        return text
    return A1_CATEGORY_ALIASES.get(text, DEFAULT_CATEGORY)


def derive_entry(adapters: object) -> dict | None:
    """由首个可推导 adapter 推导 B1 entry；无可推导项返回 None。"""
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
    """`commands[].name` → `capabilities.tools`（保持声明顺序、去重）。"""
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
    """A1 plugin.json → B1 manifest dict（先 schema 校验，再经 build_manifest 校验）。

    非法 A1 清单抛 ManifestValidationError（errors 为字段级描述）。
    """
    if not isinstance(plugin_json, dict):
        raise ManifestValidationError(["plugin.json: 必须是 JSON 对象"])
    validate_a1_manifest(plugin_json)

    name = str(plugin_json.get("name") or "").strip()
    return build_manifest(
        name=name,
        version=str(plugin_json.get("version") or "").strip(),
        # A1 schema 未声明 display_name/author（additionalProperties=false）：
        # 市场卡片展示名回落插件名，作者由上传者身份兜底，不做静默补值。
        display_name=name,
        author="",
        description=str(plugin_json.get("description") or "").strip(),
        category=map_category(plugin_json.get("category")),
        entry=derive_entry(plugin_json.get("adapters")),
        capabilities={"tools": derive_tools(plugin_json.get("commands"))},
    )

# ══════════════════════════════════════════════════════════════════════════
# 反向投影：B1 能力面 → A1 plugin.json（Issue #5518 无代码生成向导）
#
# 上面 derive_market_manifest 解决「只产出 A1 的包如何上架」；本段解决
# 「平台自己生成插件包时如何同时产出两份清单」——A1 由 B1 `capabilities.tools`
# 机械投影（无人工判断），保证同一份能力面在两套口径下逐条对齐。
# ══════════════════════════════════════════════════════════════════════════

# D7 引擎全集：schema 对 cli/http/script 三型要求 compat.engines minItems 6
A1_FULL_ENGINES = ("opencode", "codearts", "hermes", "codex", "dsh", "hwcloud")
# MCP 两型（mcp-stdio/mcp-remote）schema 限定 engines items const codex
A1_MCP_ENGINES = ("codex",)

# 首版规约（#1795）：源文档版本非 semver 时回落 0.0.1，不静默编造版本号
A1_FIRST_VERSION = "0.0.1"
A1_DEFAULT_NAME = "generated-plugin"
A1_DEFAULT_COMMAND = "run"
A1_MAX_COMMANDS = 128          # plugin.schema.json commands.maxItems
A1_MAX_DESCRIPTION = 2000      # plugin.schema.json description.maxLength
A1_MAX_COMMAND_DESCRIPTION = 1000

_PLUGIN_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
_COMMAND_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,62}$")
_SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+(-[0-9A-Za-z.-]+)?(\+[0-9A-Za-z.-]+)?$")

# A1 schema adapters[].url pattern：仅 https 绝对端点（http/mcp-remote 两型共用同一门禁）
HTTPS_ENDPOINT_RE = re.compile(r"^https://[A-Za-z0-9.:/_%~#?=&+\-@\[\]]+$")
_NETWORK_DOMAIN_RE = re.compile(
    r"^(\*\.)?[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$")


def normalize_plugin_name(raw, fallback: str = A1_DEFAULT_NAME) -> str:
    """任意名 → A1 `name`（`^[a-z0-9][a-z0-9-]{0,62}$`）；不可归一化回落 fallback。"""
    text = re.sub(r"[^a-z0-9-]+", "-", str(raw or "").strip().lower())
    text = re.sub(r"-{2,}", "-", text).strip("-")[:63]
    return text if _PLUGIN_NAME_RE.match(text) else fallback


def normalize_command_name(raw, fallback: str = A1_DEFAULT_COMMAND) -> str:
    """任意 operationId/tool 名 → A1 `command.name`（`^[a-z0-9][a-z0-9_.-]{0,62}$`）。"""
    text = re.sub(r"[^a-z0-9_.-]+", "_", str(raw or "").strip().lower())
    text = re.sub(r"_{2,}", "_", text).strip("_.-")[:63]
    return text if _COMMAND_NAME_RE.match(text) else fallback


def normalize_version(raw, fallback: str = A1_FIRST_VERSION) -> str:
    """源版本 → semver；非 semver（如 "1.2"）回落首版规约 0.0.1（不编造补位）。"""
    text = str(raw or "").strip()
    return text if _SEMVER_RE.match(text) else fallback


def network_host(url: str) -> str:
    """URL → 出网域名（permissions.network 条目）；不合 schema 域名规则时返回空串。"""
    host = str(url or "").split("://", 1)[-1].split("/")[0].split("@")[-1]
    host = host.split(":", 1)[0].strip().lower()
    return host if _NETWORK_DOMAIN_RE.match(host) else ""


def _command_entries(tools, adapter_id: str, fallback: str) -> list:
    """capabilities.tools[] → commands[]（名字归一化、去重、描述截断）。"""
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
    """B1 能力面 manifest → A1 plugin.json 机械投影（Issue #5518）。

    - `name`/`version`/`description` 直映，但按 A1 口径归一化
      （name 小写连字符、version semver，非法版本回落 0.0.1）；
    - `adapter` 由调用方按源构造（transport/url/command + compat.engines）；
    - `commands` 由 `capabilities.tools[]` 逐条投影（名字归一化 + 描述截断 + 单 adapter），
      tools 为空时命令面为空 → 拒绝生成（A1 schema commands.minItems=1）；
    - 投影结果立刻过 `check_schema`（error 级），不过即抛 ManifestValidationError：
      生成器不允许把坏清单交到上传链。
    """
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


# ══════════════════════════════════════════════════════════════════════════
# 生成期结构化错误（Issue #5518）：convert 内核只抛这一种异常，
# 薄端点据此统一 4xx + ValidationError 清单（前端 L0 错误面板零分支复用）。
# ══════════════════════════════════════════════════════════════════════════

class PluginGenerationError(Exception):
    """插件生成失败：携带 check/code/path/reason/hint 结构化错误清单。"""

    def __init__(self, errors):
        self.errors = [e for e in errors if e is not None]
        super().__init__("; ".join(e.reason for e in self.errors))


def source_error(code: str, reason: str, hint: str, *, check: str = "source",
                 path: str = "source") -> "object":
    """构造一条结构化生成错误（validator.ValidationError，error 级）。

    check 默认 `source`（源/文档/开关类问题），SSRF/可达性类沿用 `probe`
    （与 L0 探测器同一口径，前端展示同一套字段）。
    """
    from src.domains.mgmt.plugin_market.validator import ValidationError

    return ValidationError(check=check, code=code, path=path, reason=reason, hint=hint)
