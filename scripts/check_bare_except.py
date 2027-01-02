from __future__ import annotations

import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASELINE = 0
_SKIP_DIRS = frozenset({"node_modules", "__pycache__", ".venv", "venv", ".pytest_cache", ".git"})


def _scan(root: Path) -> tuple[list[str], list[str]]:
    hits: list[str] = []
    parse_errors: list[str] = []
    for path in sorted(root.rglob("*.py")):
        if _SKIP_DIRS.intersection(path.parts):
            continue
        rel = path.relative_to(ROOT) if path.is_relative_to(ROOT) else path
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except Exception as exc:
            parse_errors.append(f"{rel}: {type(exc).__name__}: {exc}")
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.ExceptHandler) and node.type is None:
                hits.append(f"{rel}:{node.lineno} 裸 except 会吞掉 KeyboardInterrupt / SystemExit")
    return hits, parse_errors


def main() -> int:
    target = sys.argv[1] if len(sys.argv) > 1 else "src"
    root = (ROOT / target) if not Path(target).is_absolute() else Path(target)
    if not root.is_dir():
        print(f"✗ bare-except gate: 扫描根不存在 {root}（显式失败，不静默跳过）")
        return 1

    hits, parse_errors = _scan(root)
    if parse_errors:
        print(f"✗ bare-except gate: {len(parse_errors)} 个文件解析失败（显式失败）：")
        for err in parse_errors[:20]:
            print("  " + err)
        return 1

    current = len(hits)
    print(f"bare-except gate: 裸 except {current} / 基线 {BASELINE}（{root}）")
    if current > BASELINE:
        print("\n✗ 裸 except 吞掉 BaseException（基线 0）：")
        for hit in hits[:50]:
            print("  " + hit)
        print("\n修复：改为 except Exception:，除非确有捕获 BaseException 的理由。")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
