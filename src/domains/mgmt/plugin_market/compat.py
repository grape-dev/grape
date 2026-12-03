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
"""
from __future__ import annotations

from src.domains.mgmt.plugin_market.manifest import (
    DEFAULT_CATEGORY,
    KNOWN_CATEGORIES,
    ManifestValidationError,
    build_manifest,
)
from src.domains.mgmt.plugin_market.validator import check_schema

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