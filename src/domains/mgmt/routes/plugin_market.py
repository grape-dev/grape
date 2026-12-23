"""插件市场路由：L0 校验发布门禁（Issue #1079，总纲 #1078 A1）。

发布链路接入点：上传/上架前强校验 plugin.json 与插件包。
- POST /api/plugin-market/validate          manifest JSON 门禁（schema 结构校验 + 可选探测）
- POST /api/plugin-market/validate-package  插件包 zip 门禁（schema + 禁二进制 + 可选探测）
- POST /api/plugin-market/convert           无代码生成向导：OpenAPI URL / MCP 地址 /
  现有 Skill → 插件包预览（Issue #5518，纯预览：不入库、不落盘）
拒绝时返回结构化错误清单（check/code/path/reason/hint/severity）。
"""
from src.kernel.audit.decorators import audited
import base64
import io
import json
import os
import tempfile
import zipfile
from typing import Literal

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from pydantic import BaseModel

from src.api.deps import get_current_user_or_api_key
from src.domains.mgmt.plugin_market.manifest import (
    DEFAULT_CATEGORY,
    ManifestValidationError,
    first_version_warnings,
)
from src.domains.mgmt.plugin_market.openapi_converter import (
    PluginPackage,
    convert_openapi_from_url,
)
from src.domains.mgmt.plugin_market.package import pack_files, verify_package
from src.domains.mgmt.plugin_market.validator import (
    SEVERITY_ERROR,
    check_schema,
    validate_for_publish,
    validate_manifest,
)

router = APIRouter(prefix="/api/plugin-market", tags=["plugin-market"])

# 插件包 zip 大小上限（压缩包本身；与 skills 上传同量级）
MAX_PACKAGE_BYTES = int(os.environ.get("PLUGIN_MAX_PACKAGE_BYTES", str(50 * 1024 * 1024)))
# zip 炸弹防护：解压后总大小上限（复用 skills 上传 MAX_EXTRACT_BYTES 同模式，解压前校验不落盘）
MAX_EXTRACT_BYTES = int(os.environ.get("PLUGIN_MAX_EXTRACT_BYTES", str(100 * 1024 * 1024)))
# 上传流分块读取块大小：累计超限立即中断，避免全量缓冲超大包
_UPLOAD_CHUNK_BYTES = 1024 * 1024


class ManifestValidateBody(BaseModel):
    manifest: dict
    probe: bool = False


# 桶B B4：显式 OID（auto 生成含 api_ 被 #1259 校验拒）
def _authz_manifest_check(manifest: dict) -> dict:
    """插件 manifest 的 authz 声明检查（可选；未声明不阻断存量插件）。"""
    from scripts.authz_plugin_lint import CODE_RE
    from scripts.authz_capability_coverage import catalog_codes

    caps = manifest.get("authz_capabilities")
    if caps is None:
        return {"declared": False, "errors": [], "warnings": ["AUTHZ_CAPABILITIES_MISSING"]}
    if not isinstance(caps, list):
        return {"declared": True, "errors": ["AUTHZ_CAPABILITIES_INVALID"],
                "warnings": []}
    try:
        catalog = catalog_codes()
    except Exception:  # noqa: BLE001 - 目录不可读时按空集，仍能校验格式/重复
        catalog = set()
    seen: set[str] = set()
    errors: list[str] = []
    for item in caps:
        code = str((item or {}).get("code") or "") if isinstance(item, dict) else ""
        if not CODE_RE.match(code):
            errors.append(f"CAPABILITY_CODE_INVALID:{code}")
        if code in seen:
            errors.append(f"CAPABILITY_DUPLICATE:{code}")
        seen.add(code)
        if code and code not in catalog:
            errors.append(f"UNKNOWN_CAPABILITY:{code}")
    return {"declared": True, "errors": errors, "warnings": []}


@router.post("/validate", operation_id="plugin_market_validate")
@audited
def validate_plugin(body: ManifestValidateBody, _user: dict = Depends(get_current_user_or_api_key)):
    """上架前 manifest 门禁：schema 结构校验；probe=true 时附带免凭据命令探测。

    直接复用校验器公开入口 validate_manifest（探测 exec 白名单强制），
    路由层不自行拼装报告/反 import 校验器私有件。
    """
    authz = _authz_manifest_check(body.manifest)
    if authz["declared"] and authz["errors"]:
        raise HTTPException(status_code=400, detail={
            "code": 400, "error_code": "AUTHZ_MANIFEST_INVALID",
            "message": "authz_capabilities invalid", "errors": authz["errors"],
        })
    result = validate_manifest(body.manifest, probe=body.probe)
    if isinstance(result, dict):
        result["authz"] = authz
    return result


def _locate_plugin_dir(root: str) -> str:
    """定位含 plugin.json 的目录：根目录优先，其次唯一一级子目录（zip 外层包了目录）。"""
    if os.path.isfile(os.path.join(root, "plugin.json")):
        return root
    entries = [e for e in os.listdir(root) if not e.startswith("__")]
    dirs = [e for e in entries if os.path.isdir(os.path.join(root, e))]
    if len(dirs) == 1:
        candidate = os.path.join(root, dirs[0])
        if os.path.isfile(os.path.join(candidate, "plugin.json")):
            return candidate
    return root


def _read_upload_limited(file: UploadFile, limit: int) -> bytes:
    """分块读取上传流：累计超过 limit 立即 413 中断，不全量缓冲超大包。"""
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = file.file.read(_UPLOAD_CHUNK_BYTES)
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            raise HTTPException(status_code=413, detail={
                "code": 413, "message": f"插件包超过大小上限 {limit} 字节"})
        chunks.append(chunk)
    return b"".join(chunks)


# 桶B B4：显式 OID
@router.post("/validate-package", operation_id="plugin_market_validate_package")
@audited
def validate_plugin_package(
    file: UploadFile = File(...),
    probe: bool = Form(False),
    _user: dict = Depends(get_current_user_or_api_key),
):
    """上传门禁：插件包 zip 解包后做 schema + 禁二进制（+ 可选探测）。

    同步 def 路由（FastAPI 自动进线程池）：zip 校验/解压/子进程探测均为阻塞
    操作，不占用事件循环；上传流分块读取，累计超限立即 413，不全量缓冲。
    """
    content = _read_upload_limited(file, MAX_PACKAGE_BYTES)
    try:
        zf = zipfile.ZipFile(io.BytesIO(content))
        if zf.testzip() is not None:
            raise zipfile.BadZipFile("zip 内存在损坏条目")
    except zipfile.BadZipFile:
        raise HTTPException(status_code=400, detail={
            "code": 400, "message": "非法 zip 包：无法解压，请检查打包产物"})
    with tempfile.TemporaryDirectory(prefix="plugin-validate-") as td:
        total = sum((info.file_size or 0) for info in zf.infolist())
        if total > MAX_EXTRACT_BYTES:
            raise HTTPException(status_code=400, detail={
                "code": 400,
                "message": f"ZIP 解压后总大小超过 {MAX_EXTRACT_BYTES // (1024 * 1024)}MB 上限"})
        zf.extractall(td)  # ZipFile.extract 对路径穿越条目做了净化
        return validate_for_publish(_locate_plugin_dir(td), probe=probe)


# ══════════════════════════════════════════════════════════════════════════
# 无代码生成向导（Issue #5518）：OpenAPI URL / MCP 地址 / 现有 Skill → 插件包预览
#
# 纯预览语义：不入库、不落盘（不传 converter 的 out_dir），只把生成物
# （B1 manifest + A1 plugin.json + 文件清单 + 预览告警 + 包字节）回给前端；
# 上架仍走既有 `validate-package` + `plugins/upload` 链，错误面板零分支复用。
# ══════════════════════════════════════════════════════════════════════════

class ConvertBody(BaseModel):
    """生成向导入参：source_type 决定 source 语义（文档地址 / MCP 地址 / 技能 id）。"""

    source_type: Literal["openapi_url", "mcp_url", "skill_id"]
    source: str
    overrides: dict | None = None   # name/display_name/category/description/commands 勾选


def _fetch_source_text(url: str) -> str:
    """OpenAPI 文档地址抓取（测试注入点：monkeypatch 本函数即可离线跑端到端）。"""
    from src.domains.mgmt.plugin_market.source_fetch import fetch_text

    return fetch_text(url)


def _discover_mcp_tools(url: str) -> list:
    """MCP 工具发现（测试注入点；缺省 JSON-RPC tools/list，SSRF 同源）。"""
    from src.domains.mgmt.plugin_market.mcp_converter import discover_tools

    return discover_tools(url)


def _load_skill_source(skill_id: str, user: dict) -> tuple:
    """读技能包（元数据 + SKILL.md 原文）。

    复用技能详情的读链（`routes.skills.get_skill_detail_by_id`）：归属校验、
    OBS/本地存储分支、名称解析全部同一实现，向导不另写一套权限判定。
    """
    from src.domains.mgmt.routes.skills import get_skill_detail_by_id

    detail = get_skill_detail_by_id(str(skill_id), user=user, repo="")
    return detail, (detail or {}).get("content") or ""


def _mcp_default_name(url: str) -> str:
    from src.domains.mgmt.plugin_market.compat import normalize_plugin_name

    host = str(url or "").split("://", 1)[-1].split("/")[0]
    return normalize_plugin_name(host, fallback="mcp-plugin")


def _apply_command_selection(package: PluginPackage, selected) -> PluginPackage:
    """命令勾选（预览编辑项）：capabilities.tools ↔ commands 严格 1:1 同步裁剪。

    两清单必须同源：只裁 A1 会让 B1 市场卡片命令面与 A1 命令面分叉（#5430 的
    一致性口径在生成链路同样成立），故这里同时重写两份清单 JSON。
    """
    if selected is None:
        return package
    from src.domains.mgmt.plugin_market.compat import PluginGenerationError, source_error

    wanted = {str(n) for n in selected if str(n).strip()}
    commands = package.plugin_json.get("commands") or []
    tools = ((package.manifest.get("capabilities") or {}).get("tools") or [])
    keep = [i for i, c in enumerate(commands) if c.get("name") in wanted]
    if not wanted or not keep:
        raise PluginGenerationError([source_error(
            "override.no_commands",
            "命令勾选为空：A1 清单要求至少一个 command"
            if not wanted else f"勾选的命令不在能力面里: {sorted(wanted)}",
            "至少保留一个命令后再生成（命令面为空无法上架）",
            check="override", path="commands",
        )])
    if len(keep) == len(commands):
        return package

    package.plugin_json["commands"] = [commands[i] for i in keep]
    package.manifest.setdefault("capabilities", {})["tools"] = [
        tools[i] for i in keep if i < len(tools)]
    package.files["plugin.json"] = json.dumps(package.plugin_json, ensure_ascii=False, indent=2) + "\n"
    package.files["manifest.json"] = json.dumps(package.manifest, ensure_ascii=False, indent=2) + "\n"
    return package


def _preview_l0(package: PluginPackage) -> dict:
    """生成物静态自检（预览用）：A1 schema + 包自检，error 级逐条返回。

    与上架链同一口径但不执行任何探测/子进程（纯静态），失败即回结构化清单。
    """
    findings = [e.as_dict() for e in check_schema(package.plugin_json)]
    errors = [f for f in findings if f["severity"] == SEVERITY_ERROR]
    warnings = [f for f in findings if f["severity"] != SEVERITY_ERROR]
    for message in verify_package(package):
        errors.append({
            "check": "package", "code": "package.self_check", "path": "package",
            "reason": message, "hint": "生成器产物自检失败，请报告该问题", "severity": SEVERITY_ERROR,
        })
    return {"valid": not errors, "errors": errors, "warnings": warnings}


def _convert_source(body: ConvertBody, user: dict) -> PluginPackage:
    """三源收敛到同一 PluginPackage（含 A1+B1+filed）；失败抛结构化错误。"""
    from src.domains.mgmt.plugin_market.compat import PluginGenerationError, source_error
    from src.domains.mgmt.plugin_market.mcp_converter import convert_mcp_to_plugin
    from src.domains.mgmt.plugin_market.skill_converter import convert_skill_to_plugin

    overrides = body.overrides or {}
    source = str(body.source or "").strip()
    if not source:
        raise PluginGenerationError([source_error(
            "source.required", "必须提供源（OpenAPI 文档地址 / MCP 地址 / 技能 id）",
            "在向导第一步填写源后再生成")])

    name = str(overrides.get("name") or "")
    display_name = overrides.get("display_name")
    category = str(overrides.get("category") or DEFAULT_CATEGORY)
    description = str(overrides.get("description") or "")

    if body.source_type == "openapi_url":
        package = convert_openapi_from_url(
            source, name=name, category=category, display_name=display_name,
            description=description, fetcher=_fetch_source_text)
    elif body.source_type == "mcp_url":
        package = convert_mcp_to_plugin(
            source, name=name or _mcp_default_name(source), category=category,
            display_name=display_name, description=description,
            tools=_discover_mcp_tools(source))
    else:
        skill, content = _load_skill_source(source, user)
        package = convert_skill_to_plugin(
            skill, content, name=name, category=category,
            display_name=display_name, description=description)
    return _apply_command_selection(package, overrides.get("commands"))


def _preview_payload(body: ConvertBody, package: PluginPackage) -> dict:
    """预览响应：双清单 + 命令面 + 文件 + 告警 + 静态自检 + 包字节。"""
    plugin_json = package.plugin_json
    filename = f"{plugin_json['name']}-{plugin_json['version']}.zip"
    return {
        "source_type": body.source_type,
        "manifest": package.manifest,
        "plugin_json": plugin_json,
        "commands": plugin_json.get("commands") or [],
        "files": package.files,
        "warnings": [w.as_dict() for w in (package.warnings or [])]
                    + [{"check": "manifest", "code": "manifest.first_version",
                        "path": "version", "reason": text, "hint": "", "severity": "warning"}
                       for text in first_version_warnings(package.manifest)],
        "l0": _preview_l0(package),
        "package": {
            "filename": filename,
            "base64": base64.b64encode(pack_files(package.files)).decode("ascii"),
        },
    }


@router.post("/convert", operation_id="plugin_market_convert",
             summary="Preview generated plugin package (OpenAPI URL / MCP address / skill)")
@audited
def convert_plugin_source(body: ConvertBody, user: dict = Depends(get_current_user_or_api_key)):
    """无代码生成向导薄端点（Issue #5518）：源 → 插件包预览。

    同步 def（FastAPI 进线程池）：文档抓取/MCP 探测均为阻塞操作。纯预览：
    不入库、不落盘；上架仍走 `validate-package` + `plugins/upload`。
    源不可用 / 生成物不合规一律 4xx + `check/code/path/reason/hint` 结构化清单。
    """
    from src.domains.mgmt.plugin_market.compat import PluginGenerationError

    try:
        package = _convert_source(body, user)
    except PluginGenerationError as e:
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "error_code": "PLUGIN_CONVERT_INVALID",
            "message": "插件生成失败：源不可用或生成物不合规",
            "errors": [err.as_dict() for err in e.errors],
        })
    except ManifestValidationError as e:
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "error_code": "PLUGIN_CONVERT_INVALID",
            "message": "插件生成失败：清单未通过 schema 校验",
            "errors": [{
                "check": "schema", "code": "schema.generation", "path": "(root)",
                "reason": message, "hint": "按提示修正源参数或预览覆盖项",
                "severity": SEVERITY_ERROR,
            } for message in e.errors],
        })
    return _preview_payload(body, package)
