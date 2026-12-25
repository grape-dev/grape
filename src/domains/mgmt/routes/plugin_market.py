from src.kernel.audit.decorators import audited
import base64
import io
import json
import os
import re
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

MAX_PACKAGE_BYTES = int(os.environ.get("PLUGIN_MAX_PACKAGE_BYTES", str(50 * 1024 * 1024)))
MAX_EXTRACT_BYTES = int(os.environ.get("PLUGIN_MAX_EXTRACT_BYTES", str(100 * 1024 * 1024)))
_UPLOAD_CHUNK_BYTES = 1024 * 1024
MAX_PACKAGE_ENTRIES = int(os.environ.get("PLUGIN_MAX_PACKAGE_ENTRIES", "10000"))
MAX_COMPRESSION_RATIO = float(os.environ.get("PLUGIN_MAX_COMPRESSION_RATIO", "100"))
_ZIP_RATIO_MIN_BYTES = 1024 * 1024
_ZIP_READ_CHUNK_BYTES = 64 * 1024
_ZIP_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_ZIP_ALLOWED_TYPE_BITS = (0, 0o100000, 0o040000)


class ManifestValidateBody(BaseModel):
    manifest: dict
    probe: bool = False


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


@router.post("/validate", operation_id="plugin_market_validate")
@audited
def validate_plugin(body: ManifestValidateBody, _user: dict = Depends(get_current_user_or_api_key)):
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


def _validate_zip_entries(infos: list[zipfile.ZipInfo]) -> None:
    if len(infos) > MAX_PACKAGE_ENTRIES:
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "message": f"ZIP 条目数超过 {MAX_PACKAGE_ENTRIES} 上限"})
    for info in infos:
        name = info.filename
        if not name or not name.strip() or "\x00" in name:
            raise HTTPException(status_code=400, detail={
                "code": 400, "message": "非法 zip 包：包含非法条目名"})
        if name.startswith(("/", "\\")) or _ZIP_DRIVE_RE.match(name):
            raise HTTPException(status_code=400, detail={
                "code": 400, "message": "非法 zip 包：包含绝对路径条目"})
        if ".." in re.split(r"[/\\]", name) or name == ".":
            raise HTTPException(status_code=400, detail={
                "code": 400, "message": "非法 zip 包：包含路径穿越条目"})
        type_bits = (info.external_attr >> 16) & 0o170000
        if type_bits not in _ZIP_ALLOWED_TYPE_BITS:
            raise HTTPException(status_code=400, detail={
                "code": 400, "message": "非法 zip 包：包含符号链接或特殊文件条目"})


def _check_zip_compression_ratio(infos: list[zipfile.ZipInfo]) -> None:
    for info in infos:
        size = int(info.file_size or 0)
        compressed = int(info.compress_size or 0)
        if size < _ZIP_RATIO_MIN_BYTES:
            continue
        if compressed <= 0 or size / compressed > MAX_COMPRESSION_RATIO:
            raise HTTPException(status_code=400, detail={
                "code": 400, "message": "非法 zip 包：压缩比异常"})


def _extract_zip_checked(zf: zipfile.ZipFile, infos: list[zipfile.ZipInfo],
                         dest_dir: str) -> None:
    real_root = os.path.realpath(dest_dir)
    os.makedirs(real_root, exist_ok=True)
    for info in infos:
        target = os.path.realpath(os.path.join(real_root, info.filename))
        if target != real_root and not target.startswith(real_root + os.sep):
            raise HTTPException(status_code=400, detail={
                "code": 400, "message": "非法 zip 包：条目逃逸解压目录"})
    total = 0
    for info in infos:
        target = os.path.join(real_root, info.filename)
        if info.is_dir():
            os.makedirs(target, exist_ok=True)
            continue
        parent = os.path.dirname(target)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with zf.open(info, "r") as src, open(target, "wb") as dst:
            while True:
                chunk = src.read(_ZIP_READ_CHUNK_BYTES)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_EXTRACT_BYTES:
                    raise HTTPException(status_code=400, detail={
                        "code": 400,
                        "message": f"ZIP 解压后总大小超过 {MAX_EXTRACT_BYTES // (1024 * 1024)}MB 上限"})
                dst.write(chunk)


@router.post("/validate-package", operation_id="plugin_market_validate_package")
@audited
def validate_plugin_package(
    file: UploadFile = File(...),
    probe: bool = Form(False),
    _user: dict = Depends(get_current_user_or_api_key),
):
    content = _read_upload_limited(file, MAX_PACKAGE_BYTES)
    try:
        zf = zipfile.ZipFile(io.BytesIO(content))
    except zipfile.BadZipFile:
        raise HTTPException(status_code=400, detail={
            "code": 400, "message": "非法 zip 包：无法解压，请检查打包产物"})
    with zf:
        infos = zf.infolist()
        _validate_zip_entries(infos)
        total = sum((info.file_size or 0) for info in infos)
        if total > MAX_EXTRACT_BYTES:
            raise HTTPException(status_code=400, detail={
                "code": 400,
                "message": f"ZIP 解压后总大小超过 {MAX_EXTRACT_BYTES // (1024 * 1024)}MB 上限"})
        _check_zip_compression_ratio(infos)
        try:
            if zf.testzip() is not None:
                raise zipfile.BadZipFile("zip 内存在损坏条目")
        except zipfile.BadZipFile:
            raise HTTPException(status_code=400, detail={
                "code": 400, "message": "非法 zip 包：无法解压，请检查打包产物"})
        with tempfile.TemporaryDirectory(prefix="plugin-validate-") as td:
            _extract_zip_checked(zf, infos, td)
            return validate_for_publish(_locate_plugin_dir(td), probe=probe)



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
