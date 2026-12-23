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


STAGE_SIGNATURES = {
    "src/domains/runtime/pipeline/event_pipeline.py": ("state", "PIPELINE_STAGE_FUNCS"),
    "src/domains/runtime/agents/executor.py": ("ctx", "EXEC_CONTEXT_STAGE_FUNCS"),
}

SPLIT_MODULE_RULES = {
    "src/domains/runtime/engine/service.py": {
        "stages": (
            "COMPLETE_TASK_STAGE_FUNCS", "COMPLETE_TASK_STAGE_HELPERS",
            "FAIL_TASK_STAGE_FUNCS", "FAIL_TASK_STAGE_HELPERS",
        ),
        "entries": ("complete_task", "fail_task"),
        "arg": "state",
    },
    "src/domains/runtime/pipeline/redispatch_flow.py": {
        "stages": (
            "REDISPATCH_EVENT_STAGE_FUNCS", "REDISPATCH_EVENT_STAGE_HELPERS",
        ),
        "entries": ("redispatch_event_impl",),
        "arg": "state",
    },
    "src/domains/runtime/routes/events.py": {
        "stages": (),
        "entries": ("_redispatch_event",),
        "arg": "state",
    },
    "src/domains/runtime/routes/webhook.py": {
        "stages": (
            "CROSS_PIPELINE_HANDOFF_STAGE_FUNCS",
            "CROSS_PIPELINE_HANDOFF_STAGE_HELPERS",
        ),
        "entries": ("_cross_pipeline_handoff",),
        "arg": "state",
    },
}
SPLIT_STAGE_MAX_LINES = 150
SPLIT_ENTRY_MAX_LINES = 80
SPLIT_LEGACY_LONG_FUNCS = {
    "src/domains/runtime/engine/service.py": frozenset({
        "enqueue_task", "_check_stale_queued_tasks", "claim_by_tag", "claim",
        "_update_task_status_once", "_cascade_event_terminal_impl",
        "_recover_stale_dispatched", "_create_auto_advance_a2a", "requeue_task",
        "report_messages", "_auto_advance_after_complete",
        "sync_task_session_token", "reap_stale_runtimes",
    }),
    "src/domains/runtime/routes/events.py": frozenset({
        "get_event_detail", "_run_conversation", "_execute_conv_task", "list_events",
    }),
    "src/domains/runtime/routes/webhook.py": frozenset({
        "a2a_status_endpoint", "_a2a_qa_verdict_skip_response",
        "a2a_base_sha_resolve_endpoint", "_a2a_qa_review_skip_response",
        "_a2a_guard_skip_response", "_a2a_skip_response",
    }),
}


def _check_split_module(path: Path, tree: ast.Module, rule: dict) -> list[str]:
    errors: list[str] = []
    rel = path.relative_to(ROOT)
    funcs = {n.name: n for n in ast.walk(tree)
             if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    stage_names: list[str] = []
    for const_name in rule["stages"]:
        names = _constant_stage_names(tree, const_name)
        if not names:
            errors.append(f"{rel}: 未找到拆分清单常量 `{const_name}`")
            continue
        for name in names:
            if name not in funcs:
                errors.append(f"{rel}: 清单 `{const_name}` 引用未定义函数 `{name}`")
        stage_names.extend(names)
    if stage_names:
        errors += _check_stage_signatures(path, tree, rule["arg"], tuple(stage_names))
    for name in stage_names:
        fn = funcs.get(name)
        if fn is None:
            continue
        lines = fn.end_lineno - fn.lineno + 1
        if lines > SPLIT_STAGE_MAX_LINES:
            errors.append(f"{rel}:{fn.lineno}: {name} 阶段函数 {lines} 行"
                          f"（上限 {SPLIT_STAGE_MAX_LINES}）")
    legacy_long = SPLIT_LEGACY_LONG_FUNCS.get(str(rel), frozenset())
    registered = set(stage_names) | set(rule["entries"])
    for node in tree.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if node.name in registered or node.name in legacy_long:
            continue
        lines = node.end_lineno - node.lineno + 1
        if lines > SPLIT_STAGE_MAX_LINES:
            errors.append(f"{rel}:{node.lineno}: 未登记辅助函数 {node.name} {lines} 行"
                          f"（上限 {SPLIT_STAGE_MAX_LINES}）")
    for name in rule["entries"]:
        fn = funcs.get(name)
        if fn is None:
            errors.append(f"{rel}: 未找到拆分入口 `{name}`")
            continue
        lines = fn.end_lineno - fn.lineno + 1
        if lines > SPLIT_ENTRY_MAX_LINES:
            errors.append(f"{rel}:{fn.lineno}: {name} 入口函数 {lines} 行"
                          f"（上限 {SPLIT_ENTRY_MAX_LINES}）")
        for sub in ast.walk(fn):
            if (isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name)
                    and sub.func.id == "locals"):
                errors.append(f"{rel}:{sub.lineno}: {name} 仍使用 locals()")
        if fn.args.kwarg is not None:
            errors.append(f"{rel}:{fn.lineno}: {name} 仍以 **{fn.args.kwarg.arg} 兜底")
    errors += _check_module_state_bag(path, tree, str(rel))
    return errors


def _constant_stage_names(tree: ast.Module, const_name: str) -> list[str]:
    """Read the stage-name tuple a module declares as its single source of truth.

    The gate derives the checked set from this constant instead of keeping a
    parallel literal list, so a stage added to the module's canonical tuple is
    enforced without editing the gate.
    """
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        targets = [t.id for t in node.targets if isinstance(t, ast.Name)]
        if const_name not in targets:
            continue
        if not isinstance(node.value, (ast.Tuple, ast.List)):
            break
        return [e.id for e in node.value.elts if isinstance(e, ast.Name)]
    return []


def _check_stage_signatures(path: Path, tree: ast.Module,
                            expected_arg: str, names: tuple[str, ...]) -> list[str]:
    """段函数只接收单个显式 state/ctx，且不得带默认值或多余可选参数。"""
    errors: list[str] = []
    rel = path.relative_to(ROOT)
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if node.name not in names:
            continue
        args = node.args
        positional = args.posonlyargs + args.args
        if args.vararg is not None:
            errors.append(f"{rel}:{node.lineno}: {node.name} 不得接受 *{args.vararg.arg}")
        if args.kwonlyargs:
            extra = ", ".join(a.arg for a in args.kwonlyargs)
            errors.append(f"{rel}:{node.lineno}: {node.name} 不得接受额外可选参数 ({extra})")
        if args.kwarg is not None:
            errors.append(f"{rel}:{node.lineno}: {node.name} 不得接受 **{args.kwarg.arg}")
        if [p.arg for p in positional] != [expected_arg]:
            errors.append(f"{rel}:{node.lineno}: {node.name} 必须以单个 {expected_arg} 入参")
        elif args.defaults:
            errors.append(f"{rel}:{node.lineno}: {node.name} 的 {expected_arg} 不应带默认值")
        for sub in ast.walk(node):
            if (isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name)
                    and sub.func.id == "locals"):
                errors.append(f"{rel}:{sub.lineno}: {node.name} 仍使用 locals()")
    return errors


def _allow_kwarg(rel: str) -> set[str]:
    # 容器构造函数用 ``**fields`` 收集声明字段（内部已校验未知键）；
    # 这两个是 dict 透传包装，不承载跨阶段状态。
    return {
        "src/domains/runtime/a2a_dispatch.py": {"__init__"},
        "src/domains/runtime/agents/executor.py": {"__init__"},
        "src/domains/runtime/pipeline/event_pipeline.py": {"__init__", "cursor", "_task_insert_row"},
        "src/domains/runtime/pipeline/redispatch_flow.py": {"__init__"},
        "src/domains/runtime/engine/service.py": {
            "__init__", "cursor", "issue_and_inject_session_token_safe",
            "update_task_status", "_update_task_status_once",
            "reuse_or_issue_session_token_safe",
        },
        "src/domains/runtime/routes/events.py": {
            "__init__", "cursor", "_redispatch_success", "_enqueue_task_verified",
        },
        "src/domains/runtime/routes/webhook.py": {"__init__"},
    }.get(rel, set())


_LEGACY_LOCALS = {
    "src/domains/runtime/engine/service.py": {"claim", "claim_by_tag", "report_messages"},
}


def _check_module_state_bag(path: Path, tree: ast.Module, rel: str) -> list[str]:
    """整模块扫描：禁止任何函数以 ``**kwargs`` 兜底、禁止任何 ``locals()`` 快照。"""
    errors: list[str] = []
    allow = _allow_kwarg(rel)
    legacy_locals = _LEGACY_LOCALS.get(rel, set())
    locals_exempt_lines: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                and node.name in legacy_locals:
            for sub in ast.walk(node):
                if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name) \
                        and sub.func.id == "locals":
                    locals_exempt_lines.add(sub.lineno)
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
                and node.func.id == "locals" \
                and node.lineno not in locals_exempt_lines:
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
            expected_arg, const_name = STAGE_SIGNATURES.get(rel, ("", ""))
            if expected_arg:
                names = _constant_stage_names(tree, const_name)
                rel_path = path.relative_to(ROOT)
                if not names:
                    errors.append(f"{rel_path}: 未找到阶段清单常量 `{const_name}`")
                else:
                    defined = {n.name for n in ast.walk(tree)
                               if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
                    for name in names:
                        if name not in defined:
                            errors.append(f"{rel_path}: 阶段清单 `{const_name}` "
                                          f"引用未定义函数 `{name}`")
                    errors += _check_stage_signatures(path, tree, expected_arg, tuple(names))
            if rel.endswith("a2a_dispatch.py"):
                for node in ast.walk(tree):
                    if isinstance(node, ast.AsyncFunctionDef) and node.name == "a2a_endpoint":
                        n = len(node.args.posonlyargs) + len(node.args.args) + len(node.args.kwonlyargs)
                        if n > 15:
                            errors.append(f"{path.relative_to(ROOT)}:{node.lineno}: "
                                          f"a2a_endpoint 参数 {n} 个（>15）")

    for rel, rule in SPLIT_MODULE_RULES.items():
        path = ROOT / rel
        if not path.exists():
            errors.append(f"{rel}: 文件不存在")
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        errors += _check_split_module(path, tree, rule)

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
