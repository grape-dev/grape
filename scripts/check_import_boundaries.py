"""Import boundary ratchet gate: runtime -> src.api reverse imports and alias files.

Fails when a runtime module gains more `src.api` imports than the baseline, or
when a `sys.modules[__name__]` alias file reappears under `src/api`.
"""
from __future__ import annotations

import argparse
import ast
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RUNTIME_ROOT = ROOT / "src" / "domains" / "runtime"
API_ROOT = ROOT / "src" / "api"
BASELINE = ROOT / "configs" / "import_boundaries_baseline.json"


def _rel_key(path: Path) -> str:
    resolved = path.resolve()
    try:
        return resolved.relative_to(ROOT).as_posix()
    except ValueError:
        parts = resolved.parts
        if "src" in parts:
            idx = len(parts) - 1 - list(reversed(parts)).index("src")
            return "/".join(parts[idx:])
        return resolved.as_posix()


def _iter_py(root: Path) -> list[Path]:
    return sorted(root.rglob("*.py")) if root.is_dir() else []


def collect_reverse_imports(runtime_root: Path | None = None) -> dict[str, int]:
    root = Path(runtime_root) if runtime_root is not None else RUNTIME_ROOT
    counts: dict[str, int] = {}
    for path in _iter_py(root):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except SyntaxError as exc:
            raise SystemExit(f"import-boundaries gate: parse failed {path}: {exc}") from exc
        count = 0
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                module = node.module or ""
                if module == "src.api" or module.startswith("src.api."):
                    count += 1
            elif isinstance(node, ast.Import):
                if any(a.name == "src.api" or a.name.startswith("src.api.") for a in node.names):
                    count += 1
        if count:
            counts[_rel_key(path)] = count
    return counts


def _is_alias_assignment(node: ast.AST) -> bool:
    if not isinstance(node, ast.Assign):
        return False
    for target in node.targets:
        if not isinstance(target, ast.Subscript):
            continue
        value = target.value
        if not (isinstance(value, ast.Attribute) and value.attr == "modules"):
            continue
        sl = target.slice
        if isinstance(sl, ast.Name) and sl.id == "__name__":
            return True
    return False


def find_alias_files(api_root: Path | None = None) -> list[str]:
    root = Path(api_root) if api_root is not None else API_ROOT
    found: list[str] = []
    for path in _iter_py(root):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except SyntaxError as exc:
            raise SystemExit(f"import-boundaries gate: parse failed {path}: {exc}") from exc
        if any(_is_alias_assignment(node) for node in ast.walk(tree)):
            found.append(_rel_key(path))
    return sorted(found)


def load_baseline(path: Path | None = None) -> dict:
    baseline_path = Path(path) if path is not None else BASELINE
    return json.loads(baseline_path.read_text(encoding="utf-8"))


def evaluate(reverse: dict[str, int], aliases: list[str], baseline: dict,
             runtime_root: Path | None = None, api_root: Path | None = None) -> list[str]:
    del runtime_root, api_root
    allowed_reverse = {str(k): int(v) for k, v in (baseline.get("reverse_imports") or {}).items()}
    allowed_aliases = set(baseline.get("alias_files") or [])
    violations: list[str] = []
    for key in sorted(reverse):
        count = int(reverse[key])
        allowed = allowed_reverse.get(key, 0)
        if count > allowed:
            violations.append(
                f"{key}: runtime->api reverse imports {count} exceeds baseline {allowed}")
    for key in sorted(aliases):
        if key not in allowed_aliases:
            violations.append(f"{key}: sys.modules[__name__] alias file is not allowed")
    return violations


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--update-baseline", action="store_true")
    args = parser.parse_args(argv)

    reverse = collect_reverse_imports()
    aliases = find_alias_files()

    if args.update_baseline:
        BASELINE.write_text(
            json.dumps({"reverse_imports": reverse, "alias_files": aliases}, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        print(f"import-boundaries baseline updated: {len(reverse)} files / {sum(reverse.values())} imports")
        return 0

    baseline = load_baseline()
    violations = evaluate(reverse, aliases, baseline)
    if violations:
        print(f"import-boundaries gate FAILED: {len(violations)} violation(s)")
        for v in violations:
            print("  " + v)
        return 1
    print(f"import-boundaries gate PASS: {len(reverse)} files / {sum(reverse.values())} imports, "
          f"{len(aliases)} alias files")
    return 0


if __name__ == "__main__":
    sys.exit(main())
