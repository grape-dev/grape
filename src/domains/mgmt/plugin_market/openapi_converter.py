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

    operation_id: str
    method: str
    path: str
    summary: str = ""
    tag: str = "default"


@dataclass
class CapabilitySurface:

    title: str = ""
    version: str = ""
    description: str = ""
    base_url: str = ""
    auth_required: bool = False
    operations: list = field(default_factory=list)
    tags: list = field(default_factory=list)


@dataclass
class PluginPackage:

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
    return json.dumps(str(value), ensure_ascii=False)


def _doc_text(value: str) -> str:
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
