#!/usr/bin/env python3
"""运行域纯读路径 db_lock / 重复 schema 探测静态门禁（Issue #7715，棘轮）。

两道门禁：

1. 纯读路径禁新增进程级 ``db_lock``：
   函数体内含读取 SQL（SELECT / PRAGMA table_info / SHOW COLUMNS /
   information_schema）且不含写 SQL（INSERT/UPDATE/DELETE/REPLACE/ALTER/DROP/CREATE），
   却仍用 ``with db_lock``（或别名）包围——判为纯读路径持锁。
   存量实现登记在 ``configs/read_path_lock_baseline.json``（键 ``path::func``），
   只拦新增/计数增加；读路径迁出后可用 ``--update-baseline`` 收紧。
   写路径/事务（同函数含写 SQL 或写入 helper 调用）不在禁止范围。

2. 同一函数内禁止重复探测同列：
   AST 统计 ``column_exists(c, "table", "col")`` 与
   ``_events_column_exists(c, "col")``（口径 table=events）在单个函数内对同一
   (table, column) 的探测次数，>1 即失败（进程级 schema_probe 缓存应让一个函数
   复用一次探测结果）。

用法：
  python3 scripts/check_read_path_lock.py
  python3 scripts/check_read_path_lock.py --list
  python3 scripts/check_read_path_lock.py --update-baseline
"""
from __future__ import annotations

import argparse
import ast
import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SRC = REPO / "src" / "domains" / "runtime"
BASELINE = REPO / "configs" / "read_path_lock_baseline.json"

LOCK_NAMES = {"db_lock", "_db_lock"}
READ_SQL_RE = re.compile(
    r"(?<![.\w])(?:\bSELECT\b|\bPRAGMA\s+table_info\b|\bSHOW\s+COLUMNS\b|\binformation_schema\b)(?![\w.])",
    re.I)
WRITE_SQL_RE = re.compile(
    r"(?<![.\w])(?:\bINSERT\b|\bUPDATE\b|\bDELETE\b|\bREPLACE\b|\bALTER\b|\bDROP\b|\bCREATE\b)(?![\w.])",
    re.I)


def _call_name(node: ast.Call) -> str:
    f = node.func
    if isinstance(f, ast.Name):
        return f.id
    if isinstance(f, ast.Attribute):
        return f.attr
    return ""


def _lock_aliases(tree: ast.AST) -> set[str]:
    aliases = set(LOCK_NAMES)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for a in node.names:
                if a.name in LOCK_NAMES:
                    aliases.add(a.asname or a.name)
        elif isinstance(node, ast.Assign):
            val = node.value
            if (isinstance(val, ast.Name) and val.id in LOCK_NAMES) or (
                    isinstance(val, ast.Attribute) and val.attr in LOCK_NAMES):
                for tgt in node.targets:
                    if isinstance(tgt, ast.Name):
                        aliases.add(tgt.id)
    return aliases


def _is_lock_expr(node: ast.AST, aliases: set[str]) -> bool:
    if isinstance(node, ast.Name):
        return node.id in aliases
    if isinstance(node, ast.Attribute):
        return node.attr in LOCK_NAMES
    if isinstance(node, ast.Call):
        return _call_name(node) in aliases
    return False


def _own_nodes(fn: ast.AST):
    """Yield nodes of this function body excluding nested function/class defs."""
    stack = list(ast.iter_child_nodes(fn))
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            continue
        yield node
        stack.extend(ast.iter_child_nodes(node))


def _function_locks_and_sql(fn: ast.AST, aliases: set[str]):
    locks = 0
    has_read = False
    has_write = False
    for node in _own_nodes(fn):
        if isinstance(node, ast.With):
            if any(_is_lock_expr(it.context_expr, aliases) for it in node.items):
                locks += 1
        elif isinstance(node, ast.Call):
            if _call_name(node) in ("acquire",) and isinstance(node.func, ast.Attribute):
                if _is_lock_expr(node.func.value, aliases):
                    locks += 1
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            sql = node.value
            if READ_SQL_RE.search(sql):
                has_read = True
            if WRITE_SQL_RE.search(sql):
                has_write = True
    return locks, has_read, has_write


def _rel(path: Path) -> str:
    try:
        return str(path.relative_to(REPO))
    except ValueError:
        return str(path)


def _collect_pure_read_locks() -> dict[str, int]:
    out: dict[str, int] = {}
    for path in sorted(SRC.rglob("*.py")):
        rel = _rel(path)
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except Exception as e:
            print(f"WARN: 跳过无法解析的文件 {rel}: {e}", file=sys.stderr)
            continue
        aliases = _lock_aliases(tree)
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            locks, has_read, has_write = _function_locks_and_sql(fn, aliases)
            if locks > 0 and has_read and not has_write:
                out[f"{rel}::{fn.name}"] = locks
    return out


def _probe_key(call: ast.Call) -> tuple[str, str] | None:
    name = _call_name(call)
    if name == "_events_column_exists":
        if len(call.args) >= 2 and isinstance(call.args[1], ast.Constant) \
                and isinstance(call.args[1].value, str):
            return ("events", call.args[1].value)
        return None
    if name == "column_exists":
        if len(call.args) >= 3 and isinstance(call.args[1], ast.Constant) \
                and isinstance(call.args[2], ast.Constant) \
                and isinstance(call.args[1].value, str) \
                and isinstance(call.args[2].value, str):
            return (call.args[1].value, call.args[2].value)
    return None


def _collect_duplicate_probes() -> list[dict]:
    hits: list[dict] = []
    for path in sorted(SRC.rglob("*.py")):
        rel = _rel(path)
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except Exception as e:
            print(f"WARN: 跳过无法解析的文件 {rel}: {e}", file=sys.stderr)
            continue
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            counts: Counter = Counter()
            first_line: dict = {}
            for node in _own_nodes(fn):
                if not isinstance(node, ast.Call):
                    continue
                key = _probe_key(node)
                if key is None:
                    continue
                counts[key] += 1
                first_line.setdefault(key, node.lineno)
            for (table, col), count in counts.items():
                if count > 1:
                    hits.append({
                        "file": rel, "func": fn.name, "line": first_line[(table, col)],
                        "table": table, "column": col, "count": count,
                    })
    return hits


def _load_baseline() -> dict[str, int]:
    if not BASELINE.exists():
        return {}
    try:
        data = json.loads(BASELINE.read_text(encoding="utf-8"))
    except Exception as e:
        print(f"WARN: 读取基线失败 {_rel(BASELINE)}: {e}", file=sys.stderr)
        return {}
    items = data.get("items") or {}
    if isinstance(items, dict):
        return {str(k): int(v) for k, v in items.items()}
    return {}


def _write_baseline(items: dict[str, int]) -> None:
    payload = {
        "total": sum(items.values()),
        "items": dict(sorted(items.items())),
    }
    BASELINE.parent.mkdir(parents=True, exist_ok=True)
    BASELINE.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
                        encoding="utf-8")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--list", action="store_true", dest="show_all")
    ap.add_argument("--update-baseline", action="store_true")
    args = ap.parse_args(argv)

    current = _collect_pure_read_locks()
    duplicates = _collect_duplicate_probes()

    if args.update_baseline:
        _write_baseline(current)
        print(f"baseline updated: {sum(current.values())} 处 / {len(current)} 个函数"
              f"（{_rel(BASELINE)}）")

    baseline = _load_baseline()
    base_total = sum(baseline.values())
    print(f"read-path-lock: 当前 {sum(current.values())} / 基线 {base_total}")

    if args.show_all:
        for key, n in sorted(current.items()):
            print(f"  {key} x{n}")
        for d in duplicates:
            print(f"  duplicate-probe {d['file']}::{d['func']} "
                  f"{d['table']}.{d['column']} x{d['count']} (line {d['line']})")

    violations = []
    for key, n in sorted(current.items()):
        allowed = baseline.get(key, 0)
        if n > allowed:
            violations.append(f"{key}: {n} > baseline {allowed}")

    failed = False
    if violations:
        failed = True
        print("FAIL: 纯读路径新增/扩大进程级 db_lock 临界区（应走 runtime_read）：",
              file=sys.stderr)
        for v in violations:
            print(f"  ✗ {v}", file=sys.stderr)
    if duplicates:
        failed = True
        print("FAIL: 同一函数内重复探测同一列（应复用一个 column_exists 结果）：",
              file=sys.stderr)
        for d in duplicates:
            print(f"  ✗ {d['file']}::{d['func']} {d['table']}.{d['column']} "
                  f"x{d['count']} line {d['line']}", file=sys.stderr)
    if failed:
        return 1
    if sum(current.values()) < base_total:
        print("  ↓ 比基线少，可 --update-baseline 收紧", file=sys.stderr)
    print("OK: 纯读路径未新增 db_lock，且无重复 schema 探测")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
