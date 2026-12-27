from __future__ import annotations

from src.domains.mgmt.plugin_market import manifest as manifest_mod
from src.domains.mgmt.plugin_market import validator as validator_mod


def _fmt(findings) -> list:
    return [f"{e.path}: {e.reason}（{e.hint}）" for e in findings]


def _binary_file_errors(file_names) -> list:
    errors = []
    for rel in file_names or []:
        name = str(rel).replace("\\", "/").lstrip("/")
        lower = name.lower()
        for suffix in validator_mod.BINARY_SUFFIXES:
            if lower.endswith(suffix):
                errors.append(
                    f"{name}: 检测到二进制产物（后缀 {suffix}）——"
                    f"插件包仅允许文本产物（脚本/manifest/skills），"
                    f"请移除二进制文件并在安装期由用户环境提供可执行依赖")
                break
    return errors


def _entry_probe_static_errors(manifest) -> list:
    if not isinstance(manifest, dict):
        return []
    entry = manifest.get("entry")
    if not isinstance(entry, dict):
        return []
    errors = []
    kind = entry.get("kind")
    command = entry.get("command")
    if kind == "mcp_stdio" or (command and kind in (None, "mcp_stdio")):
        if not isinstance(command, str) or not command.strip():
            errors.append("entry.command: kind=mcp_stdio 时必填")
        elif "/" in command or "\\" in command or ".." in command:
            errors.append(
                f"entry.command: 不允许路径分隔符/路径穿越: {command}"
                f"（command 只允许可执行文件名，如 demo-weather）")
    url = entry.get("url") or entry.get("base_url")
    if isinstance(url, str) and url.strip():
        scheme = url.split("://", 1)[0].lower()
        if scheme not in ("http", "https"):
            errors.append(
                f"entry.url: 仅支持 http/https 端点（实际 scheme: {scheme or '缺失'}）")
    return errors


def _schema_errors(manifest) -> list:
    schema_manifest = manifest if isinstance(manifest, dict) else {}
    name = schema_manifest.get("name") if isinstance(schema_manifest, dict) else None
    if isinstance(name, str) and name.startswith("@"):
        try:
            from src.domains.mgmt.plugin_market.security import parse_plugin_name
            _owner, bare = parse_plugin_name(name)
            if bare:
                schema_manifest = dict(schema_manifest, name=bare)
        except Exception:
            pass
    return list(manifest_mod.validate_manifest(schema_manifest))


def validate_plugin_manifest(manifest, file_names) -> tuple:
    errors = _schema_errors(manifest)
    errors += _binary_file_errors(file_names)
    safe_manifest = manifest if isinstance(manifest, dict) else {}
    errors += _fmt(validator_mod._check_command_paths(safe_manifest))
    errors += _fmt(validator_mod._check_bundled_skill_paths(safe_manifest))
    errors += _entry_probe_static_errors(manifest)
    return (not errors, errors)


def plugin_warnings(manifest) -> list:
    if _schema_errors(manifest):
        return []
    return list(manifest_mod.first_version_warnings(manifest))
