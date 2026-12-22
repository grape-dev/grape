#!/usr/bin/env python3
"""运行域状态契约门禁（Issue #7688）。

禁止 event_pipeline / executor 回退到无类型状态袋（``locals()`` 快照、``**extra``
兜底），禁止 a2a 路由回退到 ``_A2A_DISPATCH_PARAMS`` + ``globals().get()`` 注入表。
三模块的状态/依赖必须走显式的 ``PipelineState`` / ``ExecutionContext`` /
``A2ADispatchDeps`` 容器。
"""
from __future__ import annotations

import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# (relative_path, [forbidden source substrings])
FORBIDDEN = [
    ("src/domains/runtime/pipeline/event_pipeline.py",
     ["_pipeline_snap(", "_pipeline_extra_ns"]),
    ("src/domains/runtime/agents/executor.py",
     ["_ro_snap(", "_ro_extra_ns", "_ctx.update("]),
    ("src/domains/runtime/a2a_dispatch.py",
     ["_A2A_DISPATCH_PARAMS", "**_extra"]),
]

# a2a 路由层不得再用注入表快照依赖
WEBHOOK_FORBIDDEN = ["_A2A_DISPATCH_PARAMS", "globals().get(_n)"]


def _strip_comment(line: str) -> str:
    return line.split("#", 1)[0]


def _check_source(path: Path, needles: list[str]) -> list[str]:
    errors: list[str] = []
    if not path.exists():
        return [f"{path}: 文件不存在"]
    for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        code = _strip_comment(line)
        for needle in needles:
            if needle in code:
                errors.append(f"{path.relative_to(ROOT)}:{lineno}: 禁止状态袋回退 `{needle}`")
    return errors


def _check_stage_signatures(path: Path, tree: ast.Module, prefix: str) -> list[str]:
    """段函数只接收显式 state/ctx，禁止 **kwargs 吸收与 locals() 快照。"""
    errors: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if not node.name.startswith(prefix):
            continue
        if node.args.kwarg is not None:
            errors.append(f"{path.relative_to(ROOT)}:{node.lineno}: "
                          f"{node.name} 仍有 **{node.args.kwarg.arg}")
        for sub in ast.walk(node):
            if (isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name)
                    and sub.func.id == "locals"):
                errors.append(f"{path.relative_to(ROOT)}:{sub.lineno}: "
                              f"{node.name} 仍使用 locals()")
    return errors


def _allow_kwarg(rel: str) -> set[str]:
    # 容器构造函数用 ``**fields`` 收集声明字段（内部已校验未知键）；
    # 这两个是 dict 透传包装，不承载跨阶段状态。
    return {
        "src/domains/runtime/a2a_dispatch.py": {"__init__"},
        "src/domains/runtime/agents/executor.py": {"__init__"},
        "src/domains/runtime/pipeline/event_pipeline.py": {"__init__", "cursor", "_task_insert_row"},
    }.get(rel, set())


def _check_module_state_bag(path: Path, tree: ast.Module, rel: str) -> list[str]:
    """整模块扫描：禁止任何函数以 ``**kwargs`` 兜底、禁止任何 ``locals()`` 快照。"""
    errors: list[str] = []
    allow = _allow_kwarg(rel)
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.args.kwarg is not None and node.name not in allow:
                errors.append(f"{path.relative_to(ROOT)}:{node.lineno}: "
                              f"{node.name} 仍以 **{node.args.kwarg.arg} 兜底")
            if node.args.kwarg is not None and node.name == "__init__" \
                    and node.args.kwarg.arg not in ("fields",):
                errors.append(f"{path.relative_to(ROOT)}:{node.lineno}: "
                              f"{node.name} 的容器构造必须校验 **fields，而非 **{node.args.kwarg.arg}")
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) \
                and node.func.id == "locals":
            errors.append(f"{path.relative_to(ROOT)}:{node.lineno}: 禁止 locals() 状态快照")
    return errors


def main() -> int:
    errors: list[str] = []
    for rel, needles in FORBIDDEN:
        path = ROOT / rel
        errors += _check_source(path, needles)
        if path.exists():
            tree = ast.parse(path.read_text(encoding="utf-8"))
            errors += _check_module_state_bag(path, tree, rel)
            if rel.endswith("event_pipeline.py"):
                errors += _check_stage_signatures(path, tree, "_stage_")
            elif rel.endswith("executor.py"):
                errors += _check_stage_signatures(path, tree, "_run_once_")
            elif rel.endswith("a2a_dispatch.py"):
                for node in ast.walk(tree):
                    if isinstance(node, ast.AsyncFunctionDef) and node.name == "a2a_endpoint":
                        n = len(node.args.posonlyargs) + len(node.args.args) + len(node.args.kwonlyargs)
                        if n > 15:
                            errors.append(f"{path.relative_to(ROOT)}:{node.lineno}: "
                                          f"a2a_endpoint 参数 {n} 个（>15）")

    errors += _check_source(ROOT / "src/domains/runtime/routes/webhook.py", WEBHOOK_FORBIDDEN)

    if errors:
        print("✗ 状态契约门禁失败：", file=sys.stderr)
        for e in errors:
            print(f"  {e}", file=sys.stderr)
        return 1
    print("状态契约门禁 OK（event_pipeline / executor / a2a 均为显式 typed state）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
