#!/usr/bin/env python3
from __future__ import annotations

import argparse
import ast
import json
import sys
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

SCAN_ROOTS = (
    "src/domains/runtime",
    "src/domains/insight",
    "apps/runtime/worker/main.py",
    "apps/runtime/webhook/main.py",
    "apps/insight/main.py",
)

_BANNED_SYMBOLS = {"MgmtServiceRemote"}

_REMOTE_CLIENT_NAMES = {"GsbClient", "ServiceHttpClient"}

_BANNED_REGISTRY_NAME = "_PROVIDERS"

_SUFFIXES = {".py"}


@dataclass
class Violation:
    root: str
    path: Path
    line: int
    kind: str
    detail: str

    def render(self) -> str:
        try:
            rel = self.path.relative_to(REPO_ROOT)
        except ValueError:
            rel = self.path
        return f"[{self.root}] {rel}:{self.line} {self.kind}: {self.detail}"


def _call_target_name(node: ast.Call) -> str:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return ""


def _collect_client_aliases(tree: ast.AST) -> dict[str, str]:
    aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name in _REMOTE_CLIENT_NAMES and alias.asname:
                    aliases[alias.asname] = alias.name
    return aliases


def scan_tree(tree: ast.AST, path: Path, root: str) -> list[Violation]:
    found: list[Violation] = []
    client_aliases = _collect_client_aliases(tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[-1] in _BANNED_SYMBOLS:
                    found.append(Violation(root, path, node.lineno,
                                           "banned-import", f"import {alias.name}"))
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name in _BANNED_SYMBOLS:
                    found.append(Violation(root, path, node.lineno,
                                           "banned-import",
                                           f"from {node.module or '.'} import {alias.name}"))
        elif isinstance(node, ast.Name):
            if node.id in _BANNED_SYMBOLS:
                found.append(Violation(root, path, node.lineno,
                                       "banned-symbol", f"reference {node.id}"))
            elif node.id == _BANNED_REGISTRY_NAME:
                found.append(Violation(root, path, node.lineno,
                                       "registry-bypass", f"access {node.id}"))
        elif isinstance(node, ast.Attribute):
            if node.attr in _BANNED_SYMBOLS:
                found.append(Violation(root, path, node.lineno,
                                       "banned-symbol", f"reference {node.attr}"))
        elif isinstance(node, ast.Call):
            target = _call_target_name(node)
            target = client_aliases.get(target, target)
            if target in _REMOTE_CLIENT_NAMES and node.args:
                first = node.args[0]
                if isinstance(first, ast.Constant) and isinstance(first.value, str) \
                        and first.value.strip().lower() == "mgmt":
                    found.append(Violation(root, path, node.lineno,
                                           "mgmt-remote-client",
                                           f'{target}("mgmt", ...)'))
    return found


def scan_roots(roots: list[Path]) -> tuple[list[Violation], int]:
    violations: list[Violation] = []
    files = 0
    for root in roots:
        if not root.exists():
            violations.append(Violation(str(root), root, 0,
                                        "missing-root", f"scan root not found: {root}"))
            continue
        if root.is_file():
            candidates = [root]
        else:
            candidates = sorted(
                p for p in root.rglob("*") if p.suffix in _SUFFIXES and p.is_file()
            )
        for path in candidates:
            files += 1
            try:
                tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            except SyntaxError as exc:
                violations.append(Violation(str(root), path, exc.lineno or 0,
                                            "syntax-error", str(exc)))
                continue
            violations.extend(scan_tree(tree, path, str(root)))
    return violations, files


def annotate_primitives() -> list[dict]:
    sys.path.insert(0, str(REPO_ROOT))
    from src.kernel.gsb.route_config import PUBLIC_PRIMITIVES

    rows: list[dict] = []
    for domain, prims in PUBLIC_PRIMITIVES.items():
        for name in prims:
            if domain == "mgmt":
                policy = ("lib-only for runtime|insight callers (forbidden matrix); "
                          "no remote channel")
            else:
                policy = "baseline lib; no remote channel this phase"
            rows.append({"route_key": f"{domain}.{name}", "policy": policy})
    return rows


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="GSB forbidden-matrix static gate")
    parser.add_argument("--annotate", action="store_true",
                        help="输出 public 原语清单逐个归属标注")
    parser.add_argument("--json", action="store_true", dest="as_json",
                        help="机器可读输出（CI 归档）")
    args = parser.parse_args(argv)

    roots = [REPO_ROOT / r for r in SCAN_ROOTS]
    violations, files = scan_roots(roots)

    primitives = annotate_primitives() if args.annotate or args.as_json else []

    if args.as_json:
        print(json.dumps({
            "files_scanned": files,
            "violations": [
                {"path": str(v.path.relative_to(REPO_ROOT)), "line": v.line,
                 "kind": v.kind, "detail": v.detail, "root": v.root}
                for v in violations
            ],
            "primitives": primitives,
        }, ensure_ascii=False, indent=2))
    else:
        if args.annotate:
            print(f"== public 原语归属标注（{len(primitives)} 条，禁止矩阵口径） ==")
            for row in primitives:
                print(f"  {row['route_key']:<40} {row['policy']}")
            print()
        for v in violations:
            print(f"FAIL {v.render()}")
        print(f"scanned {files} files under {[str(r) for r in roots]}: "
              f"{'PASS' if not violations else 'FAIL'}")

    if files == 0:
        print("[FATAL] fail-closed: no source file scanned", file=sys.stderr)
        return 2
    return 1 if violations else 0


if __name__ == "__main__":
    raise SystemExit(main())
