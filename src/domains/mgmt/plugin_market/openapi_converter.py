"""OpenAPI 转换器（Issue #1094，总纲 #1078 D3 M1）。

设计依据：docs/issue-1094/plugin-market-import-design.md §6
链路：解析 OpenAPI 文档 → 能力面分析（operations 按 tag 分组，对接 plugin-creator
能力面输入口径）→ 生成插件封装包（manifest.json + openapi.json + CAPABILITY.md +
wrapper/rest_client.py），产出经 package 校验后交 plugin-tester 契约校验（D1 #1092
合入后接入，转换器只负责长出可上架插件形态）。

公开 seam：
- analyze_capabilities(openapi_doc) -> CapabilitySurface
- convert_openapi_to_plugin(openapi_doc, name｜url, ..., out_dir=None) -> PluginPackage
  （Issue #5518 起同一包同时产出 B1 manifest.json 与 A1 plugin.json，
   A1 由 capabilities.tools 机械投影，见 plugin_market/compat.project_a1_manifest）
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

from src.domains.mgmt.plugin_market.compat import (
    A1_FULL_ENGINES,
    HTTPS_ENDPOINT_RE,
    network_host,
    normalize_plugin_name,
    project_a1_manifest,
)
from src.domains.mgmt.plugin_market.manifest import (
    DEFAULT_CATEGORY,
    MANIFEST_SCHEMA_VERSION,
    ManifestValidationError,
    build_manifest,
)

_HTTP_METHODS = ("get", "put", "post", "delete", "options", "head", "patch", "trace")
_TOOL_NAME_RE = re.compile(r"[^a-zA-Z0-9_]+")


@dataclass
class Operation:
    """能力面原子操作（一次 path×method 调用）。"""

    operation_id: str
    method: str
    path: str
    summary: str = ""
    tag: str = "default"


@dataclass
class CapabilitySurface:
    """能力面分析结果：对接 plugin-creator 的能力面输入。"""

    title: str = ""
    version: str = ""
    description: str = ""
    base_url: str = ""
    auth_required: bool = False
    operations: list = field(default_factory=list)
    tags: list = field(default_factory=list)


@dataclass
class PluginPackage:
    """插件封装包：B1 manifest + A1 plugin_json + 包内文件 + 生成期软提示。"""

    manifest: dict
    files: dict = field(default_factory=dict)
    plugin_json: dict = field(default_factory=dict)
    warnings: list = field(default_factory=list)


def _sanitize_tool_name(raw: str) -> str:
    name = _TOOL_NAME_RE.sub("_", raw)
    name = re.sub(r"_+", "_", name).strip("_")
    if not name:
        return "op"
    if name[0].isdigit():
        name = "op_" + name
    return name


def _py_literal(value: str) -> str:
    """JSON 字符串即合法 Python 字面量；统一转义，禁止把外部文本拼进代码。"""
    return json.dumps(str(value), ensure_ascii=False)


def _doc_text(value: str) -> str:
    """写入三引号文档的文本：去换行并避免提前闭合。"""
    escaped_quotes = '\\' + '"' + '\\' + '"' + '\\' + '"'
    return (
        str(value)
        .replace("\\", "\\\\")
        .replace('"""', escaped_quotes)
        .replace("\n", " ")
    )


def _fallback_id(method: str, path: str) -> str:
    return _sanitize_tool_name(f"{method}_{path}")


def analyze_capabilities(openapi_doc: dict) -> CapabilitySurface:
    """从 OpenAPI 文档提取能力面（operations/tags/base_url/auth）。"""
    info = openapi_doc.get("info") or {}
    servers = openapi_doc.get("servers") or []
    security_schemes = (openapi_doc.get("components") or {}).get("securitySchemes") or {}

    surface = CapabilitySurface(
        title=info.get("title", ""),
        version=str(info.get("version", "")),
        description=info.get("description", ""),
        base_url=(servers[0] or {}).get("url", "") if servers else "",
        auth_required=bool(security_schemes),
    )

    used_ids: set = set()
    for path, path_item in (openapi_doc.get("paths") or {}).items():
        if not isinstance(path_item, dict):
            continue
        for method in _HTTP_METHODS:
            op = path_item.get(method)
            if not isinstance(op, dict):
                continue
            if op.get("operationId"):
                op_id = _sanitize_tool_name(op["operationId"])
            else:
                op_id = _fallback_id(method, path)
            if op_id in used_ids:
                suffix = 2
                while f"{op_id}_{suffix}" in used_ids:
                    suffix += 1
                op_id = f"{op_id}_{suffix}"
            used_ids.add(op_id)
            tags = op.get("tags") or []
            surface.operations.append(
                Operation(
                    operation_id=op_id,
                    method=method,
                    path=path,
                    summary=op.get("summary") or op.get("description") or "",
                    tag=tags[0] if tags else "default",
                )
            )

    surface.tags = sorted({op.tag for op in surface.operations})
    return surface


_CLIENT_TEMPLATE = '''\
"""Generated REST client for plugin {plugin_name}.

由 grape OpenAPI 转换器生成（Issue #1094，src/plugin_market/openapi_converter.py）。
能力面来源：{api_title} {api_version}。
"""
from __future__ import annotations

import httpx


class RestClient:
    """对 {base_url} 的薄封装：每个 OpenAPI operation 一个方法。"""

    def __init__(self, base_url={base_url}, api_key=None, timeout=30.0):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        headers = {{"Accept": "application/json"}}
        if api_key:
            headers["Authorization"] = f"Bearer {{api_key}}"
        self._client = httpx.Client(base_url=self.base_url, timeout=timeout, headers=headers)

    def close(self):
        self._client.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

{methods}
'''


def _generate_client(source: str, plugin_name: str, surface: CapabilitySurface) -> str:
    methods = []
    seen = set()
    for op in surface.operations:
        # 每方法只封装 HTTP 调用语义；参数拼装留给 plugin-creator 精化。
        # 外部 OpenAPI 的 operationId/summary/path 全部经白名单/字面量转义，
        # 绝不原样拼进 Python（Issue #5518 wrapper 注入整改）。
        safe_id = _sanitize_tool_name(op.operation_id)
        base_id = safe_id
        suffix = 2
        while safe_id in seen:
            safe_id = f"{base_id}_{suffix}"
            suffix += 1
        seen.add(safe_id)
        doc = f"{op.summary or op.operation_id} [{op.method.upper()} {op.path}]"
        methods.append(
            f"    def {safe_id}(self, params=None, json=None):\n"
            f"        {_py_literal(doc)}\n"
            f"        resp = self._client.request(\n"
            f"            {_py_literal(op.method.upper())},\n"
            f"            {_py_literal(op.path)},\n"
            f"            params=params,\n"
            f"            json=json,\n"
            f"        )\n"
            f"        resp.raise_for_status()\n"
            f"        return resp.json()\n"
        )
    return source.format(
        plugin_name=_doc_text(plugin_name),
        api_title=_doc_text(surface.title),
        api_version=_doc_text(surface.version),
        base_url=_py_literal(surface.base_url),
        methods="\n".join(methods),
    )


def _generate_capability_md(surface: CapabilitySurface, manifest: dict) -> str:
    lines = [
        f"# {manifest['display_name']} 能力面分析",
        "",
        f"- API：{surface.title} {surface.version}",
        f"- base_url：{surface.base_url}",
        f"- 需凭据：{'是' if surface.auth_required else '否'}",
        f"- 操作数：{len(surface.operations)}",
        f"- 标签：{', '.join(surface.tags)}",
        "",
        "## 操作清单（plugin-creator 能力面输入）",
        "",
        "| 工具名 | 方法 | 路径 | 说明 | 标签 |",
        "|--------|------|------|------|------|",
    ]
    for op in surface.operations:
        summary = (op.summary or "-").replace("|", "\\|")
        lines.append(f"| `{op.operation_id}` | {op.method.upper()} | `{op.path}` | {summary} | {op.tag} |")
    return "\n".join(lines) + "\n"


def convert_openapi_to_plugin(
    openapi_doc: dict,
    name: str,
    author: str = "",
    category: str = DEFAULT_CATEGORY,
    display_name: str | None = None,
    description: str = "",
    out_dir: str | None = None,
) -> PluginPackage:
    """从 OpenAPI 文档长出可上架插件封装包（B1 + A1 双清单）。

    - manifest（B1）：source=openapi，entry=rest(base_url)，capabilities.tools=操作清单
    - plugin_json（A1）：adapters=[http] + commands=capabilities.tools 机械投影
      （Issue #5518；`contracts/plugin.schema.json` 只允许 https 远端端点，
      非 https/相对 base_url 直接拒绝——不产出必然被 L0 拒的清单）
    - files：manifest.json / plugin.json / openapi.json（原文档规范化落盘）/
      CAPABILITY.md / wrapper/rest_client.py
    - out_dir 提供时同步写盘（物料目录生成用）
    """
    surface = analyze_capabilities(openapi_doc)
    if not HTTPS_ENDPOINT_RE.match(surface.base_url or ""):
        raise ManifestValidationError([
            "base_url: 需为绝对 https 端点（contracts/plugin.schema.json 仅允许 https "
            f"远端端点），实际 {surface.base_url or '缺失'}——请补全 OpenAPI servers[0].url",
        ])

    source_ref = ((openapi_doc.get("info") or {}).get("contact") or {}).get("url", "")
    manifest = build_manifest(
        name=name,
        version=surface.version or "1.0.0",
        display_name=display_name or surface.title or name,
        description=description or surface.description,
        author=author,
        category=category,
        source={"type": "openapi", "ref": source_ref},
        auth={"required": surface.auth_required, "notes": "securitySchemes 存在时置 True，由 tester 校验真实凭据需求" if surface.auth_required else ""},
        entry={"kind": "rest", "base_url": surface.base_url},
        capabilities={
            "tools": [
                {"name": op.operation_id, "description": op.summary or "", "method": op.method, "path": op.path}
                for op in surface.operations
            ]
        },
    )

    # A1 由 B1 能力面机械投影；投影后过 schema（error 级）自检
    host = network_host(surface.base_url)
    plugin_json = project_a1_manifest(
        manifest,
        adapter={
            "id": "rest-api",
            "transport": "http",
            "url": surface.base_url,
            "compat": {"engines": list(A1_FULL_ENGINES)},
        },
        permissions={"network": [host]} if host else None,
    )

    normalized_doc = json.loads(json.dumps(openapi_doc, ensure_ascii=False, sort_keys=True))
    normalized_doc["_meta"] = {"generated_by": "grape-plugin-market"}
    # 文档名可能与 A1 归一化后的插件名不同（A1 name 只允许小写连字符），
    # wrapper 里的 class 注释跟随 A1 实名，保证两份清单口径一致
    plugin_name = plugin_json["name"]

    package = PluginPackage(
        manifest=manifest,
        plugin_json=plugin_json,
        files={
            "manifest.json": json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
            "plugin.json": json.dumps(plugin_json, ensure_ascii=False, indent=2) + "\n",
            "openapi.json": json.dumps(normalized_doc, ensure_ascii=False, indent=2) + "\n",
            "CAPABILITY.md": _generate_capability_md(surface, manifest),
            "wrapper/rest_client.py": _generate_client(_CLIENT_TEMPLATE, plugin_name, surface),
        },
    )

    if out_dir:
        root = Path(out_dir)
        for rel, content in package.files.items():
            target = root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")

    return package


def convert_openapi_from_url(
    url: str,
    name: str = "",
    author: str = "",
    category: str = DEFAULT_CATEGORY,
    display_name: str | None = None,
    description: str = "",
    fetcher=None,
) -> PluginPackage:
    """OpenAPI 文档 URL → 插件封装包（Issue #5518 无代码生成向导）。

    链路：抓取文本（`source_fetch.fetch_text`：SSRF 门禁 + 10s 超时 + 2MB 上限 +
    不跟随重定向）→ JSON/YAML 解析 → `convert_openapi_to_plugin` 双清单生成。

    `fetcher` 可注入（测试/stub，签名 (url) -> text）；`name` 缺省时取文档
    `info.title`，再回落文档地址主机名（A1 name 口径：小写连字符）。
    """
    from src.domains.mgmt.plugin_market import source_fetch

    fetcher = fetcher or source_fetch.fetch_text
    document = source_fetch.parse_openapi_document(fetcher(url))

    info = document.get("info") or {}
    fallback = normalize_plugin_name((urlparse(url).hostname or ""), fallback="openapi-plugin")
    plugin_name = normalize_plugin_name(name or info.get("title") or fallback,
                                       fallback=fallback)
    return convert_openapi_to_plugin(
        document,
        name=plugin_name,
        author=author,
        category=category,
        display_name=display_name,
        description=description,
    )
