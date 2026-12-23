"""插件 authz_capabilities 启动期扫描（advisory）。

安装前 `/api/plugin-market/validate` 已对声明做强制校验；启动期只扫描已落盘
manifest，发现非法/未知能力码写 warning，供插件作者与管理员定位，不阻断启动。
"""

from __future__ import annotations

import json
from pathlib import Path

from scripts.authz_plugin_lint import CODE_RE


def check_caps(caps) -> dict:
    if caps is None:
        return {"declared": False, "errors": [], "warnings": ["AUTHZ_CAPABILITIES_MISSING"]}
    if not isinstance(caps, list):
        return {"declared": True, "errors": ["AUTHZ_CAPABILITIES_INVALID"], "warnings": []}
    from scripts.authz_capability_coverage import catalog_codes

    try:
        catalog = catalog_codes()
    except Exception:  # noqa: BLE001
        catalog = set()
    errors: list[str] = []
    seen: set[str] = set()
    for item in caps:
        code = str((item or {}).get("code") or "") if isinstance(item, dict) else ""
        if not CODE_RE.match(code):
            errors.append(f"CAPABILITY_CODE_INVALID:{code}")
        if code in seen:
            errors.append(f"CAPABILITY_DUPLICATE:{code}")
        seen.add(code)
        if code and code not in catalog:
            errors.append(f"UNKNOWN_CAPABILITY:{code}")
    return {"declared": True, "errors": sorted(set(errors)), "warnings": []}


def scan(root: Path) -> dict:
    errors: list[dict] = []
    files = 0
    if root.is_dir():
        for path in root.rglob("*.json"):
            if path.name not in ("plugin.json", "manifest.json"):
                continue
            files += 1
            try:
                data = json.loads(path.read_text(encoding="utf-8-sig"))
            except Exception as exc:  # noqa: BLE001
                errors.append({"file": str(path), "errors": [f"MANIFEST_INVALID:{exc}"]})
                continue
            result = check_caps(data.get("authz_capabilities"))
            if result["errors"]:
                errors.append({"file": str(path), "errors": result["errors"]})
    return {"files": files, "errors": errors}


def scan_installed_plugins(repo_root: Path | None = None) -> dict:
    root = (repo_root or Path(__file__).resolve().parents[2]) / "plugins"
    return scan(root)