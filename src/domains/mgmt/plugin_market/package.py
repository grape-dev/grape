from __future__ import annotations

import ast
import io
import json
import zipfile
from pathlib import Path

from src.domains.mgmt.plugin_market.manifest import validate_manifest

REQUIRED_FILES = ("manifest.json",)
_REST_ENTRY_REQUIRED = ("openapi.json", "CAPABILITY.md", "wrapper/rest_client.py")


def _iter_package_files(root: Path):
    for path in sorted(root.rglob("*")):
        if path.is_file() and "__pycache__" not in path.parts:
            yield path.relative_to(root).as_posix(), path


def verify_package(package) -> list:
    errors = []
    files = getattr(package, "files", {}) or {}

    if "manifest.json" not in files:
        errors.append("manifest.json: 缺失（包必备文件）")
    else:
        try:
            manifest = json.loads(files["manifest.json"])
        except (ValueError, TypeError):
            errors.append("manifest.json: 非 JSON 文档")
        else:
            errors.extend(validate_manifest(manifest))

    entry = (getattr(package, "manifest", None) or {}).get("entry") or {}
    if entry.get("kind") == "rest":
        for rel in _REST_ENTRY_REQUIRED:
            if rel not in files:
                errors.append(f"{rel}: kind=rest 包必备文件缺失")

    for rel, content in files.items():
        if rel.endswith(".py"):
            try:
                ast.parse(content)
            except SyntaxError as exc:
                errors.append(f"{rel}: Python 语法错误 {exc.lineno}:{exc.offset}")
    return errors


def verify_package_dir(dir_path: str) -> list:
    root = Path(dir_path)
    files = {}
    for rel, path in _iter_package_files(root):
        try:
            files[rel] = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            files[rel] = ""
    manifest = {}
    manifest_path = root / "manifest.json"
    if manifest_path.exists():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (ValueError, TypeError):
            pass

    class _DirPackage:
        pass

    pkg = _DirPackage()
    pkg.manifest = manifest
    pkg.files = files
    return verify_package(pkg)


def pack_directory(dir_path: str) -> bytes:
    root = Path(dir_path)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for rel, path in _iter_package_files(root):
            zf.write(path, rel)
    return buf.getvalue()


def pack_files(files: dict) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for rel in sorted(files or {}):
            zf.writestr(rel, files[rel])
    return buf.getvalue()
