#!/usr/bin/env python3
from __future__ import annotations

import argparse
import ast
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import ratchet_common

REPO = Path(__file__).resolve().parent.parent
SRC = REPO / "src"
BASELINE = REPO / "configs" / "async_blocking_baseline.json"

SYNC_SLEEP = {"sleep"}
SUBPROCESS_FUNCS = {"run", "check_output", "check_call", "call", "Popen"}
HTTP_MODULES = {"requests"}
URLOPEN_FUNCS = {"urlopen"}

_A7_STARTUP_ONLY_FILES = {"src/api/db_setup.py"}


def _call_name(node: ast.Call) -> tuple[str, str]:
    f = node.func
    if isinstance(f, ast.Attribute):
        name = f.attr
        owner_parts: list[str] = []
        cur = f.value
        while isinstance(cur, ast.Attribute):
            owner_parts.append(cur.attr)
            cur = cur.value
        if isinstance(cur, ast.Name):
            owner_parts.append(cur.id)
        return ".".join(reversed(owner_parts)), name
    if isinstance(f, ast.Name):
        return "", f.id
    return "", ""


def _walk_body(node: ast.AST):
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            continue
        yield child
        yield from _walk_body(child)


def _scan_function(fn: ast.AST, rel: str, out: list[dict], *, in_async: bool) -> None:
    for node in _walk_body(fn):
        if not isinstance(node, ast.Call):
            continue
        owner, name = _call_name(node)
        kind = None
        if in_async and name in SYNC_SLEEP and owner in ("time", ""):
            kind = "A1 time.sleep in async"
        elif in_async and name in SUBPROCESS_FUNCS and ("subprocess" in owner or owner == ""):
            kind = "A2 subprocess in async"
        elif in_async and owner.split(".")[0] in HTTP_MODULES:
            kind = "A3 requests in async"
        elif in_async and name in URLOPEN_FUNCS:
            kind = "A4 urlopen in async"
        if kind:
            out.append({"file": rel, "line": node.lineno, "kind": kind,
                        "detail": f"{owner}.{name}" if owner else name})


def _scan_dropped_task(tree: ast.AST, rel: str, out: list[dict]) -> None:
    for fn in ast.walk(tree):
        if isinstance(fn, ast.AsyncFunctionDef):
            continue
        if not isinstance(fn, (ast.FunctionDef, ast.Module)):
            continue
        loops: set[str] = set()
        for node in _walk_body(fn):
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
                owner, name = _call_name(node.value)
                if name == "get_event_loop":
                    for t in node.targets:
                        if isinstance(t, ast.Name):
                            loops.add(t.id)
            if isinstance(node, ast.Call):
                owner, name = _call_name(node)
                if name == "create_task":
                    base = owner.split(".")[0] if owner else ""
                    is_chain = owner.endswith("get_event_loop")
                    if base in loops or is_chain:
                        out.append({"file": rel, "line": node.lineno,
                                    "kind": "A5 create_task on non-running loop",
                                    "detail": f"{owner}.create_task"})


def _is_db_lock(expr: ast.AST) -> bool:
    if isinstance(expr, ast.Name):
        return expr.id == "db_lock"
    if isinstance(expr, ast.Attribute):
        return expr.attr == "db_lock"
    return False


def _with_has_bulk(node: ast.With) -> bool:
    for sub in ast.walk(node):
        if isinstance(sub, ast.Call):
            _, name = _call_name(sub)
            if name in ("fetchall", "fetchmany", "executemany"):
                return True
    return False


def _scan_db_lock(tree: ast.AST, rel: str, out: list[dict]) -> None:
    if rel in _A7_STARTUP_ONLY_FILES:
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.AsyncFunctionDef, ast.FunctionDef, ast.Module)):
                continue
            if not isinstance(fn, ast.AsyncFunctionDef):
                continue
            for node in _walk_body(fn):
                if isinstance(node, ast.With) and any(
                        _is_db_lock(it.context_expr) for it in node.items):
                    out.append({"file": rel, "line": node.lineno,
                                "kind": "A6 db_lock in async", "detail": "with db_lock"})
        return
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.AsyncFunctionDef, ast.FunctionDef, ast.Module)):
            continue
        in_async = isinstance(fn, ast.AsyncFunctionDef)
        for node in _walk_body(fn):
            if not isinstance(node, ast.With):
                continue
            if not any(_is_db_lock(it.context_expr) for it in node.items):
                continue
            if in_async:
                out.append({"file": rel, "line": node.lineno,
                            "kind": "A6 db_lock in async", "detail": "with db_lock"})
            elif _with_has_bulk(node):
                out.append({"file": rel, "line": node.lineno,
                            "kind": "A7 db_lock around bulk scan", "detail": "with db_lock + fetchall"})


def collect() -> list[dict]:
    out: list[dict] = []
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(REPO).as_posix()
        if "__pycache__" in rel:
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.AsyncFunctionDef):
                _scan_function(node, rel, out, in_async=True)
            elif isinstance(node, ast.FunctionDef):
                _scan_function(node, rel, out, in_async=False)
        _scan_dropped_task(tree, rel, out)
        _scan_db_lock(tree, rel, out)
    return out


def _key(h: dict) -> str:
    return f"{h['file']}:{h['line']}:{h['kind']}"


def load_baseline() -> dict:
    if not BASELINE.exists():
        return {"total": 0, "by_kind": {}, "items": []}
    try:
        return json.loads(BASELINE.read_text(encoding="utf-8"))
    except Exception:
        return {"total": 0, "by_kind": {}, "items": []}


def write_baseline(hits: list[dict]) -> None:
    by_kind: dict[str, int] = {}
    for h in hits:
        by_kind[h["kind"]] = by_kind.get(h["kind"], 0) + 1
    BASELINE.parent.mkdir(parents=True, exist_ok=True)
    BASELINE.write_text(json.dumps(
        {"total": len(hits), "by_kind": dict(sorted(by_kind.items())),
         "items": sorted(_key(h) for h in hits)},
        ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--update-baseline", action="store_true")
    ap.add_argument("--allow-increase", action="store_true", dest="allow_increase",
                    help="允许 --update-baseline 抬升基线（新增违规入库的显式确认）")
    ap.add_argument("--list", action="store_true", dest="show_all")
    args = ap.parse_args()

    hits = collect()
    base = load_baseline()
    base_total = int(base.get("total") or 0)

    if args.update_baseline:
        try:
            ratchet_common.guard_update("async-blocking", base_total, len(hits),
                                        args.allow_increase)
        except ratchet_common.BaselineIncreaseRefused as exc:
            print(str(exc), file=sys.stderr)
            return 1
        write_baseline(hits)
        print(f"baseline updated: {len(hits)} 处（{BASELINE.relative_to(REPO)}）")
        base_total = len(hits)

    if args.show_all or args.update_baseline:
        for h in hits:
            print(f"  {h['file']}:{h['line']}  [{h['kind']}] {h['detail']}")

    base_items = set(base.get("items") or [])
    print(f"async-blocking: 当前 {len(hits)} / 基线 {base_total}")
    state = ratchet_common.evaluate_drift("async-blocking", base_total, len(hits))
    if state == ratchet_common.DRIFT_UP:
        print(ratchet_common.emit_drift(
            "async-blocking", base_total, len(hits), "--update-baseline --allow-increase"),
            file=sys.stderr)
        if base_items:
            new = [h for h in hits if _key(h) not in base_items]
        else:
            new = hits
        for h in new[:20]:
            print(f"  ✗ {h['file']}:{h['line']} [{h['kind']}] {h['detail']}", file=sys.stderr)
        print("同步调用必须包 asyncio.to_thread；派发必须用 get_running_loop；"
              "持 db_lock 的长查询不要让请求路径排队", file=sys.stderr)
        return 1
    if state == ratchet_common.DRIFT_DOWN:
        print(ratchet_common.emit_drift(
            "async-blocking", base_total, len(hits), "--update-baseline"), file=sys.stderr)
        return 1
    print("OK: 未新增事件循环阻塞形态")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
