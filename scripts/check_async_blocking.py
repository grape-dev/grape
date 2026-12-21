#!/usr/bin/env python3
"""异步阻塞静态检查（棘轮）。

背景：这套代码里同一个故障反复出现四次 —— 同步 DB / git / 网络调用跑在 asyncio 事件循环里，
把整个进程卡死，表现却不是「变慢」而是**远端引擎失联**（worker 不响应 → 心跳落不了库 →
引擎被判 offline）。已修过的位置：event sweeper、task sweeper、local claimer、
autopilot scheduler、grape_server 模块级迁移。

每次都是等故障出现、抓 py-spy 才定位。这个脚本让它在**提交前**就暴露。

检查项（高精度，只报确定会造成阻塞/丢弃的形态）：
  A1  async def 内直接 time.sleep(...)
  A2  async def 内直接 subprocess.run / check_output / check_call / Popen(...)
  A3  async def 内直接 requests.get/post/put/delete(...)
  A4  async def 内直接 urllib.request.urlopen(...)
  A5  非 async 上下文调用 X.get_event_loop() 后 .create_task(...) —— 无运行中 loop 时
      task 会被静默丢弃（事件写库却无人派发，2026-11-15 seq=9755 实测）

判定「在 async def 内」时只看该函数体自身，不跨嵌套 def/async def/lambda（那些各自判定）。

棘轮：现有违规数记在 configs/async_blocking_baseline.json。新增即失败；
清零或下降需要 --update-baseline 收紧（参考 foreign_table_refs.py 的做法）。
基线计数与实测不等（上升或下降）都按漂移报错：基线陈旧时笼统报「新增 N 处」会把
基线漂移误报成本任务引入的违规（Issue #5177）。抬升基线需显式 --allow-increase。

用法：
  python3 scripts/check_async_blocking.py                 # 检查（棘轮）
  python3 scripts/check_async_blocking.py --update-baseline
  python3 scripts/check_async_blocking.py --update-baseline --allow-increase  # 显式抬升
  python3 scripts/check_async_blocking.py --list          # 打印全部命中明细
"""
from __future__ import annotations

import argparse
import ast
import json
import sys
from pathlib import Path

# 同目录模块（ratchet_common）在「直接执行」与「按路径加载」两种入口下都要可解析
sys.path.insert(0, str(Path(__file__).resolve().parent))

import ratchet_common  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
SRC = REPO / "src"
BASELINE = REPO / "configs" / "async_blocking_baseline.json"

SYNC_SLEEP = {"sleep"}
SUBPROCESS_FUNCS = {"run", "check_output", "check_call", "call", "Popen"}
HTTP_MODULES = {"requests"}
URLOPEN_FUNCS = {"urlopen"}

# A7 作用域外：只跑在进程启动（import 期 / lifespan 之前）的引导模块。
_A7_STARTUP_ONLY_FILES = {"src/api/db_setup.py"}


def _call_name(node: ast.Call) -> tuple[str, str]:
    """(dotted owner, func name)。owner 取到倒数第二段，兼容 a.b.c()。"""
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
    """遍历函数体，跳过嵌套的函数/类定义（它们各自单独判定）。"""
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
    """A5：非 async 上下文里 get_event_loop().create_task(...)。

    等价形态：loop = asyncio.get_event_loop(); loop.create_task(...)
    只报「赋值来自 get_event_loop」或「直接链式调用」两种，避免误报。
    """
    for fn in ast.walk(tree):
        if isinstance(fn, ast.AsyncFunctionDef):
            continue  # async 内 get_event_loop == running loop，安全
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
    """识别 `with db_lock:` / `with foo.db_lock:`。"""
    if isinstance(expr, ast.Name):
        return expr.id == "db_lock"
    if isinstance(expr, ast.Attribute):
        return expr.attr == "db_lock"
    return False


def _with_has_bulk(node: ast.With) -> bool:
    """with 块内是否有批量扫描（fetchall / executemany / fetchmany）。"""
    for sub in ast.walk(node):
        if isinstance(sub, ast.Call):
            _, name = _call_name(sub)
            if name in ("fetchall", "fetchmany", "executemany"):
                return True
    return False


def _scan_db_lock(tree: ast.AST, rel: str, out: list[dict]) -> None:
    """A6 / A7：进程级 db_lock 的使用位置。

    这把锁是 SQLite 时代的单文件串行化手段。MySQL 后端上它纯属自伤：任何持锁的长扫描
    （sweeper 整表扫 agent_tasks/events）都会让心跳、claim、/tags、tasks/complete、
    tasks/current 一起排队 —— 实测表现为 nginx 504 与「引擎失联」，而不是“变慢”。

    A6  async def 里 `with db_lock:` —— 直接卡事件循环，一定报。
    A7  同步函数里 `with db_lock:` 且块内含 fetchall/executemany —— 长扫描持锁，报。

    `_A7_STARTUP_ONLY_FILES` 里的模块只跑在进程启动（import 期 / lifespan 之前）：
    那时事件循环还没有可拖垮的心跳，A7 的故障语义不成立。请求路径确实要跑迁移时，
    调用方必须显式 `asyncio.to_thread`（server_tasks 里的迁移调用已全部如此）。
    曾靠「整表上调基线」把这批启动期命中记进棘轮（QA G-7：上调等于豁免，不得随手抬），
    改为在此显式声明作用域，基线随之收紧到真实请求路径命中数。
    """
    if rel in _A7_STARTUP_ONLY_FILES:
        # 只做 A6 判定（async def 里持锁在启动期同样会卡住启动流程，照样报）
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
    """基线存条目快照（file:line:kind），这样新增项能被精确指出。

    只存 total 的话，失败信息只能把全部 278 条倒出来，看不出新加的是哪一处 ——
    棘轮就退化成“知道变红了但不知道为什么”。
    """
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