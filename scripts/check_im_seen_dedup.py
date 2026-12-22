#!/usr/bin/env python3
"""IM 渠道私有 seen 集合复制门禁（Issue #7728，棘轮）。

所有渠道 `channel.py`（扫描 adapters 目录，不绑定渠道名单）的入站去重统一走
`adapters/common/seen.py`：
  - 禁止再定义 `_trim_seen` / `_mark_seen`（存量已清零，任何新增即失败）；
  - 禁止在 channel.py 再手写 `in seen` / `not in seen` 会员判断；
  - 禁止在 channel.py 对 `seen` / `_seen` 直接调用 `.get` / `.pop` / `.setdefault`；
  - 各 channel.py 里 `seen` / `_seen` 字典占位数量按棘轮登记（存量在
    `configs/im_seen_dedup_baseline.json`），只允许减少，新增私有 seen 集合即失败。

用法：
  python3 scripts/check_im_seen_dedup.py
  python3 scripts/check_im_seen_dedup.py --list
"""
from __future__ import annotations

import argparse
import ast
import json
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ADAPTERS = ROOT / "src" / "domains" / "runtime" / "im" / "adapters"
BASELINE = ROOT / "configs" / "im_seen_dedup_baseline.json"
FORBIDDEN_FUNCS = {"_trim_seen", "_mark_seen"}
FORBIDDEN_METHODS = {"get", "pop", "setdefault"}


def _is_seen_target(node: ast.AST) -> bool:
    if isinstance(node, ast.Name):
        return node.id in ("seen", "_seen")
    if isinstance(node, ast.Attribute):
        return node.attr in ("seen", "_seen")
    return False


def _is_seen_expr(node: ast.AST) -> bool:
    return _is_seen_target(node)


def scan() -> Counter:
    counts: Counter = Counter()
    for path in sorted(ADAPTERS.glob("*/channel.py")):
        rel = str(path.relative_to(ROOT))
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if node.name in FORBIDDEN_FUNCS:
                    counts[f"{rel}::{node.name}_def"] += 1
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                if any(_is_seen_target(t) for t in targets):
                    counts[f"{rel}::private_seen_dict"] += 1
            elif isinstance(node, ast.Compare):
                if any(isinstance(op, (ast.In, ast.NotIn)) for op in node.ops):
                    operands = [node.left] + list(node.comparators)
                    if any(_is_seen_expr(x) for x in operands):
                        counts[f"{rel}::private_seen_membership"] += 1
            elif isinstance(node, ast.Call):
                func = node.func
                if (isinstance(func, ast.Attribute)
                        and func.attr in FORBIDDEN_METHODS
                        and _is_seen_expr(func.value)):
                    counts[f"{rel}::private_seen_container_op"] += 1
    return counts


def load_baseline() -> dict:
    if not BASELINE.exists():
        return {}
    try:
        return json.loads(BASELINE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="IM channel private seen ratchet")
    ap.add_argument("--list", action="store_true")
    args = ap.parse_args(argv)
    current = scan()
    baseline = load_baseline()
    if args.list:
        for key in sorted(set(current) | set(baseline)):
            print(f"{key}: current={current.get(key, 0)} baseline={baseline.get(key, 0)}")
        return 0
    errors: list[str] = []
    for key, n in sorted(current.items()):
        base = int(baseline.get(key, 0))
        if n > base:
            errors.append(f"{key}: 新增/复制私有 seen 实现（{base} -> {n}），请改用 adapters/common/seen.py")
    for key in sorted(set(baseline) - set(current)):
        print(f"[ratchet] {key} 已清理（baseline={baseline[key]}），请人工收紧基线",
              file=sys.stderr)
    if errors:
        for e in errors:
            print(f"[FAIL] {e}", file=sys.stderr)
        return 1
    print("check-im-seen-dedup: OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
