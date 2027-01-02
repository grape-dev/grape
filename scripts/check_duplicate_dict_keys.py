from __future__ import annotations

import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASELINE = 0


def _key_identity(node: ast.AST) -> tuple[str, object]:
    try:
        value = ast.literal_eval(node)
    except (ValueError, TypeError, SyntaxError):
        return ("ast", ast.dump(node, include_attributes=False))
    try:
        hash(value)
    except TypeError:
        return ("ast", ast.dump(node, include_attributes=False))
    return ("value", value)


def _scan(root: Path) -> tuple[list[str], list[str]]:
    dup_hits: list[str] = []
    parse_errors: list[str] = []
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(ROOT) if path.is_relative_to(ROOT) else path
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except Exception as exc:
            parse_errors.append(f"{rel}: {type(exc).__name__}: {exc}")
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Dict):
                continue
            seen: dict[tuple[str, object], int] = {}
            for key in node.keys:
                if key is None:
                    continue
                ident = _key_identity(key)
                if ident in seen:
                    dup_hits.append(
                        f"{rel}:{node.lineno} 字典重复键 `{ast.unparse(key)}` 于行 {seen[ident]} 与 {key.lineno}"
                    )
                else:
                    seen[ident] = key.lineno
    return dup_hits, parse_errors


def main() -> int:
    target = sys.argv[1] if len(sys.argv) > 1 else "src"
    root = (ROOT / target) if not Path(target).is_absolute() else Path(target)
    if not root.is_dir():
        print(f"✗ duplicate-dict-keys gate: 扫描根不存在 {root}（显式失败，不静默跳过）")
        return 1

    dup_hits, parse_errors = _scan(root)
    if parse_errors:
        print(f"✗ duplicate-dict-keys gate: {len(parse_errors)} 个文件解析失败（显式失败）：")
        for err in parse_errors[:20]:
            print("  " + err)
        return 1

    current = len(dup_hits)
    print(f"duplicate-dict-keys gate: 重复键 {current} / 基线 {BASELINE}（{root}）")
    if current > BASELINE:
        print("\n✗ 字典重复键静默覆盖前值（基线 0，无合法场景）：")
        for hit in dup_hits[:50]:
            print("  " + hit)
        print("\n修复：删除被覆盖的冗余键，保留唯一生效实现。")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
