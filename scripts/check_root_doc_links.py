from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASELINE = 0
_LINK_RE = re.compile(r"\[[^\]]+\]\(([^)]+)\)")
_EXTERNAL = ("http://", "https://", "mailto:", "ssh://", "git://", "data:")


def _scan(root: Path) -> tuple[list[str], list[str]]:
    hits: list[str] = []
    errors: list[str] = []
    for doc in sorted(root.glob("*.md")):
        try:
            text = doc.read_text(encoding="utf-8")
        except Exception as exc:
            errors.append(f"{doc.name}: {type(exc).__name__}: {exc}")
            continue
        for m in _LINK_RE.finditer(text):
            raw = m.group(1).strip().strip("<>").strip()
            target = raw.split("#", 1)[0].strip()
            if not target or target.startswith(_EXTERNAL):
                continue
            if not (root / target).exists():
                hits.append(f"{doc.name}: 失效相对链接 `{raw}`")
    return hits, errors


def main() -> int:
    root = ROOT
    hits, errors = _scan(root)
    if errors:
        print(f"✗ root-doc-links gate: {len(errors)} 个文档读取失败（显式失败）：")
        for err in errors[:20]:
            print("  " + err)
        return 1

    current = len(hits)
    print(f"root-doc-links gate: 失效链接 {current} / 基线 {BASELINE}（{root}/*.md）")
    if current > BASELINE:
        print("\n✗ 根文档存在指向不存在文件的相对链接：")
        for hit in hits[:50]:
            print("  " + hit)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
