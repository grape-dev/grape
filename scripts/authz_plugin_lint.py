"""authz_plugin_lint：插件 manifest 能力声明检查（只读）。

manifest 约定（可选写在 plugin.json/manifest.json）：
  {"capabilities":[{"code":"plugin.demo.read","method":"GET","path":"/api/plugin/demo/read"}],
   "routes":["/api/plugin/demo/read"]}

退出码：0=PASS；1=有 ERROR。WARNING 不阻断。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

CODE_RE = re.compile(r"^(platform|org|repo|self|global)\.[a-z0-9_]+\.[a-z0-9_]+$")


def _manifests(root: Path) -> list[Path]:
    names = {"plugin.json", "manifest.json"}
    return sorted(p for p in root.rglob("*.json") if p.name in names)


def lint(root: Path) -> dict:
    from scripts.authz_capability_coverage import catalog_codes

    catalog = catalog_codes()
    errors: list[dict] = []
    warnings: list[dict] = []
    seen: dict[str, str] = {}
    for path in _manifests(root):
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except Exception as exc:  # noqa: BLE001
            errors.append({"code": "MANIFEST_INVALID", "file": str(path), "detail": str(exc)[:160]})
            continue
        caps = data.get("capabilities") or []
        routes = [str(r) for r in (data.get("routes") or [])]
        if routes and not caps:
            errors.append({"code": "UNMAPPED_ROUTE", "file": str(path), "detail": "routes without capabilities"})
        declared_routes = set()
        for cap in caps:
            if not isinstance(cap, dict):
                errors.append({"code": "CAPABILITY_INVALID", "file": str(path)})
                continue
            code = str(cap.get("code") or "")
            if not CODE_RE.match(code):
                errors.append({"code": "CAPABILITY_CODE_INVALID", "file": str(path), "capability": code})
                continue
            if code in seen:
                errors.append({"code": "CAPABILITY_DUPLICATE", "file": str(path),
                               "capability": code, "first": seen[code]})
            else:
                seen[code] = str(path)
            if code not in catalog:
                errors.append({"code": "UNKNOWN_CAPABILITY", "file": str(path), "capability": code})
            path_value = str(cap.get("path") or "")
            if path_value:
                declared_routes.add(path_value)
        for route in routes:
            if route not in declared_routes:
                errors.append({"code": "ROUTE_NOT_DECLARED", "file": str(path), "route": route})
        if not caps and not routes:
            warnings.append({"code": "NO_CAPABILITIES", "file": str(path)})
    return {"errors": errors, "warnings": warnings, "result": "FAIL" if errors else "PASS"}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", required=True)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    report = lint(Path(args.dir))
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print("AUTHZ PLUGIN LINT:", report["result"])
        for item in report["errors"]:
            print("ERROR", item)
        for item in report["warnings"]:
            print("WARN", item)
    return 1 if report["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())