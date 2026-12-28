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

from src.api.deps import get_current_user_or_api_key, get_current_user_or_api_key_or_admin
from src.kernel.archive_limits import (
    PLUGIN_MAX_EXTRACT_BYTES,
    PLUGIN_MAX_PACKAGE_ENTRIES,
)
from src.kernel.safe_zip import (
    UnsafeZipEntryError,
    ZipEntryLimitError,
    ZipExtractLimitError,
    safe_extract_zip,
    validate_zip_entries,
)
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
    SchemaDependencyUnavailable,
    check_schema,
    validate_for_publish,
    validate_manifest,
)

router = APIRouter(prefix="/api/plugin-market", tags=["plugin-market"])

MAX_PACKAGE_BYTES = int(os.environ.get("PLUGIN_MAX_PACKAGE_BYTES", str(50 * 1024 * 1024)))
MAX_EXTRACT_BYTES = PLUGIN_MAX_EXTRACT_BYTES
_UPLOAD_CHUNK_BYTES = 1024 * 1024
MAX_PACKAGE_ENTRIES = PLUGIN_MAX_PACKAGE_ENTRIES


class ManifestValidateBody(BaseModel):
    manifest: dict
    probe: bool = False


def _require_probe_admin(probe: bool, user: dict) -> None:
    """过渡期闸门：探测会以子进程执行命令，仅管理台身份可开启 probe。

    普通登录用户仍可做纯静态校验；probe=true 一律 403，不因缺少沙箱而放行。
    """
    if probe and str(user.get("token_type") or "") != "admin":
        raise HTTPException(status_code=403, detail={
            "code": 403,
            "message": "probe 探测仅限管理员开启（过渡期防护）",
        })


def _authz_manifest_check(manifest: dict) -> dict:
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
    except Exception:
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


# 桶B B4：显式 OID（auto 生成含 api_ 被 OID 校验拒）
@router.post("/validate", operation_id="plugin_market_validate")
@audited
def validate_plugin(body: ManifestValidateBody, user: dict = Depends(get_current_user_or_api_key_or_admin)):
    """上架前 manifest 门禁：schema 结构校验；probe=true 时附带免凭据命令探测。

    直接复用校验器公开入口 validate_manifest（探测 exec 白名单强制），
    路由层不自行拼装报告/反 import 校验器私有件。
    """
    _require_probe_admin(body.probe, user)
    authz = _authz_manifest_check(body.manifest)
    if authz["declared"] and authz["errors"]:
        raise HTTPException(status_code=400, detail={
            "code": 400, "error_code": "AUTHZ_MANIFEST_INVALID",
            "message": "authz_capabilities invalid", "errors": authz["errors"],
        })
    try:
        result = validate_manifest(body.manifest, probe=body.probe)
    except SchemaDependencyUnavailable as e:
        raise HTTPException(status_code=503, detail={"code": 503, **e.as_detail()})
    if isinstance(result, dict):
        result["authz"] = authz
    return result


def _locate_plugin_dir(root: str) -> str:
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


@router.post("/validate-package", operation_id="plugin_market_validate_package")
@audited
def validate_plugin_package(
    file: UploadFile = File(...),
    probe: bool = Form(False),
    user: dict = Depends(get_current_user_or_api_key_or_admin),
):
    """上传门禁：插件包 zip 解包后做 schema + 禁二进制（+ 可选探测）。

    同步 def 路由（FastAPI 自动进线程池）：zip 校验/解压/子进程探测均为阻塞
    操作，不占用事件循环；上传流分块读取，累计超限立即 413，不全量缓冲。
    probe 缺省 False（仅静态校验）；probe=true 需管理员身份。
    """
    _require_probe_admin(probe, user)
    content = _read_upload_limited(file, MAX_PACKAGE_BYTES)
    try:
        zf = zipfile.ZipFile(io.BytesIO(content))
    except zipfile.BadZipFile:
        raise HTTPException(status_code=400, detail={
            "code": 400, "message": "非法 zip 包：无法解压，请检查打包产物"})
    with zf:
        infos = zf.infolist()
        total = sum((info.file_size or 0) for info in infos)
        if total > MAX_EXTRACT_BYTES:
            raise HTTPException(status_code=400, detail={
                "code": 400,
                "message": f"ZIP 解压后总大小超过 {MAX_EXTRACT_BYTES // (1024 * 1024)}MB 上限"})
        try:
            validate_zip_entries(zf, max_entries=MAX_PACKAGE_ENTRIES)
            if zf.testzip() is not None:
                raise zipfile.BadZipFile("zip 内存在损坏条目")
        except UnsafeZipEntryError as e:
            raise HTTPException(status_code=400, detail={
                "code": 400,
                "error_code": "ZIP_UNSAFE_ENTRY",
                "message": f"非法 zip 包：{e.reason}（{e.entry}）"})
        except ZipEntryLimitError:
            raise HTTPException(status_code=400, detail={
                "code": 400,
                "message": f"ZIP 条目数超过 {MAX_PACKAGE_ENTRIES} 上限"})
        except zipfile.BadZipFile:
            raise HTTPException(status_code=400, detail={
                "code": 400, "message": "非法 zip 包：无法解压，请检查打包产物"})
        with tempfile.TemporaryDirectory(prefix="plugin-validate-") as td:
            try:
                safe_extract_zip(
                    zf, td,
                    max_bytes=MAX_EXTRACT_BYTES,
                    max_entries=MAX_PACKAGE_ENTRIES)
            except UnsafeZipEntryError as e:
                raise HTTPException(status_code=400, detail={
                    "code": 400,
                    "error_code": "ZIP_UNSAFE_ENTRY",
                    "message": f"非法 zip 包：{e.reason}（{e.entry}）"})
            except ZipEntryLimitError:
                raise HTTPException(status_code=400, detail={
                    "code": 400,
                    "message": f"ZIP 条目数超过 {MAX_PACKAGE_ENTRIES} 上限"})
            except ZipExtractLimitError:
                raise HTTPException(status_code=400, detail={
                    "code": 400,
                    "message": f"ZIP 解压后总大小超过 {MAX_EXTRACT_BYTES // (1024 * 1024)}MB 上限"})
            try:
                return validate_for_publish(_locate_plugin_dir(td), probe=probe)
            except SchemaDependencyUnavailable as e:
                raise HTTPException(status_code=503, detail={"code": 503, **e.as_detail()})



class ConvertBody(BaseModel):

    source_type: Literal["openapi_url", "mcp_url", "skill_id"]
    source: str
    overrides: dict | None = None


def _fetch_source_text(url: str) -> str:
    from src.domains.mgmt.plugin_market.source_fetch import fetch_text

    return fetch_text(url)


def _discover_mcp_tools(url: str) -> list:
    from src.domains.mgmt.plugin_market.mcp_converter import discover_tools

    return discover_tools(url)


def _load_skill_source(skill_id: str, user: dict) -> tuple:
    from src.domains.mgmt.routes.skills import get_skill_detail_by_id

    detail = get_skill_detail_by_id(str(skill_id), user=user, repo="")
    return detail, (detail or {}).get("content") or ""


def _mcp_default_name(url: str) -> str:
    from src.domains.mgmt.plugin_market.compat import normalize_plugin_name

    host = str(url or "").split("://", 1)[-1].split("/")[0]
    return normalize_plugin_name(host, fallback="mcp-plugin")


def _apply_command_selection(package: PluginPackage, selected) -> PluginPackage:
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
    from src.domains.mgmt.plugin_market.compat import PluginGenerationError

    try:
        package = _convert_source(body, user)
        return _preview_payload(body, package)
    except SchemaDependencyUnavailable as e:
        raise HTTPException(status_code=503, detail={"code": 503, **e.as_detail()})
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
