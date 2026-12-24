#!/usr/bin/env python3
"""锁内重活静态门禁（Issue #7651，棘轮）。

``db_lock`` 与 ``_repo_lock`` 的临界区里不得再做子进程、网络 fetch / rebase、
进程 kill 或已知慢 helper。``scripts/check_db_lock_external_io.py`` 只匹配名字里带
IO 关键词的调用，抓不到 ``_refresh_baseline_ref`` / ``_branch_vs_baseline`` /
``_validate_issue_baseline`` 这类「普通名字、内部 fetch」的慢 helper。

本脚本按「锁块 → 外层函数 → 调用名 / _run_git 字面参数」收集违规，并检测锁内
``for`` 循环体里逐候选 ``SELECT ... WHERE id=?``（``per_candidate_sql``，Issue #7677）。
存量用 ``configs/lock_heavy_ops_baseline.json`` 棘轮登记（键为 ``path::func::label``），
新出现即失败；清理后用 ``--update-baseline`` 收紧。每条存量必须在
``configs/lock_heavy_ops_waivers.md`` 登记豁免依据，否则视为待清理。
``with _repo_lock_released(base):`` 显式放下仓库锁执行慢操作，不计违规；
``with _repo_lock_released(base):`` 块体内的慢操作不持有 ``_repo_lock``。

用法：
  python3 scripts/check_lock_heavy_ops.py
  python3 scripts/check_lock_heavy_ops.py --list
  python3 scripts/check_lock_heavy_ops.py --update-baseline
"""
from __future__ import annotations

import argparse
import ast
import json
import sys
from collections import Counter
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SRC = REPO / "src"
BASELINE = REPO / "configs" / "lock_heavy_ops_baseline.json"

LOCK_NAMES = {"db_lock", "_db_lock", "_repo_lock", "_repo_lock_with_flush"}
RELEASE_NAMES = {"_repo_lock_released"}
# 名字本身就代表锁内重活：kill 子进程、远程 fetch / rebase、慢 helper。
HEAVY_CALLS = {
    "_kill_stale_engine",
    "_refresh_baseline_ref",
    "_branch_vs_baseline",
    "_validate_issue_baseline",
    "align_diverged_worktree",
    "_self_heal_diverged_branch",
    "precheck_baseline_alignment",
    "_align_inspector_delivery",
    "_align_author_pr_delivery",
    "restore_worktree_from_bundle",
    "ensure_delivery_commit",
    "bundle_create",
    "fetch_from_bundle",
    "subprocess.run",
    "subprocess.Popen",
    "subprocess.call",
    "subprocess.check_output",
    "subprocess.check_call",
    "terminate_process_tree",
    "kill_process_tree",
    "_kill_engine_pid",
    "os.kill",
    "os.killpg",
}
HEAVY_SUBSTR = ("kill_stale", "subprocess", "urlopen")
# _run_git / _run_git_retry 只在字面参数做网络/重写动作时算重活。reset/checkout/am/
# format-patch/cherry-pick/clean 都会重写工作区或提交历史，与 rebase 同类：锁内执行
# 会让临界区随仓库规模变长，且与 ensure/cleanup 的工作区互斥语义冲突（#7677）。
GIT_HEAVY_VERBS = ("fetch", "rebase", "clone", "push", "pull",
                   "reset", "checkout", "am", "format-patch", "cherry-pick", "clean")
# 这些 helper 内部会做网络 fetch；调用方显式传 fetch=False 时锁内只读已刷新的 refs。
_FETCH_HELPERS = {"_refresh_baseline_ref", "_branch_vs_baseline"}


def _fetch_disabled(node: ast.Call) -> bool:
    """只有字面 ``fetch=False``（锁外已刷新、锁内确定只读）才算禁用。

    ``fetch=not _base_prefetched`` 是「预刷新成功才只读、失败则锁内重试」的动态形态：
    运行时可能真的在锁内 fetch，不能当作禁用。它由 ``_prefetch_retry`` 打独立标签，
    在 baseline 中登记为显式例外，从而进入棘轮统计。
    """
    for kw in node.keywords:
        if kw.arg == "fetch" and isinstance(kw.value, ast.Constant) \
                and kw.value.value is False:
            return True
    return False


def _prefetch_retry(node: ast.Call) -> bool:
    """``fetch=not _base_prefetched``：预刷新失败时锁内重试一次的显式例外形态。"""
    for kw in node.keywords:
        if kw.arg != "fetch":
            continue
        if (isinstance(kw.value, ast.UnaryOp) and isinstance(kw.value.op, ast.Not)
                and isinstance(kw.value.operand, ast.Name)
                and kw.value.operand.id == "_base_prefetched"):
            return True
    return False


def _base_ref_visible_fetch(node: ast.Call) -> bool:
    """``fetch=not _base_ref_visible``：共用 refs 已预取/预取失败时的锁内 fetch 例外。

    共用 refs 且锁外预取成功时只读；`clone --shared` 独立 origin refs 或预取失败时
    运行时确实会在锁内 fetch，故作为显式例外独立登记进 baseline 纳入棘轮。
    """
    for kw in node.keywords:
        if kw.arg != "fetch":
            continue
        if (isinstance(kw.value, ast.UnaryOp) and isinstance(kw.value.op, ast.Not)
                and isinstance(kw.value.operand, ast.Name)
                and kw.value.operand.id == "_base_ref_visible"):
            return True
    return False


def _git_heavy_verbs(node: ast.Call) -> list[str]:
    verbs: list[str] = []
    for arg in node.args:
        for sub in ast.walk(arg):
            if (isinstance(sub, ast.Constant) and isinstance(sub.value, str)
                    and sub.value in GIT_HEAVY_VERBS
                    and sub.value not in verbs):
                verbs.append(sub.value)
    return verbs


def _call_name(node: ast.Call) -> str:
    f = node.func
    if isinstance(f, ast.Name):
        return f.id
    if isinstance(f, ast.Attribute):
        base = _call_name(ast.Call(func=f.value)) if isinstance(f.value, ast.Call) else (
            f.value.id if isinstance(f.value, ast.Name) else "")
        return f"{base}.{f.attr}" if base else f.attr
    return ""


def _is_lock_expr(node: ast.AST) -> bool:
    if isinstance(node, ast.Name):
        return node.id in LOCK_NAMES
    if isinstance(node, ast.Call):
        name = _call_name(node)
        return name in LOCK_NAMES or name.rsplit(".", 1)[-1] in LOCK_NAMES
    if isinstance(node, ast.Attribute):
        return node.attr in LOCK_NAMES
    return False


def _is_release_expr(node: ast.AST) -> bool:
    if isinstance(node, ast.Name):
        return node.id in RELEASE_NAMES
    if isinstance(node, ast.Call):
        name = _call_name(node)
        return name in RELEASE_NAMES or name.rsplit(".", 1)[-1] in RELEASE_NAMES
    if isinstance(node, ast.Attribute):
        return node.attr in RELEASE_NAMES
    return False


def _walk_released(stmt: ast.AST):
    stack: list[ast.AST] = [stmt]
    while stack:
        cur = stack.pop()
        if isinstance(cur, (ast.With, ast.AsyncWith)) and any(
                _is_release_expr(item.context_expr) for item in cur.items):
            continue
        yield cur
        stack.extend(ast.iter_child_nodes(cur))


def _heavy_labels(body: list[ast.stmt]) -> list[str]:
    labels: list[str] = []
    for stmt in body:
        for node in _walk_released(stmt):
            if not isinstance(node, ast.Call):
                continue
            name = _call_name(node)
            if not name:
                continue
            short = name.rsplit(".", 1)[-1]
            if short in _FETCH_HELPERS and _fetch_disabled(node):
                continue
            if short in _FETCH_HELPERS and _prefetch_retry(node):
                # 显式例外：预刷新失败时的锁内重试，登记进 baseline 纳入棘轮。
                labels.append(f"{short}:prefetch_retry")
                continue
            if short in _FETCH_HELPERS and _base_ref_visible_fetch(node):
                # 显式例外：共享 refs 不可见（clone --shared / 预取失败）时的锁内 fetch。
                labels.append(f"{short}:base_ref_visible_fetch")
                continue
            if name in HEAVY_CALLS or short in HEAVY_CALLS or short in LOCK_NAMES:
                if short in LOCK_NAMES:
                    continue
                if name in HEAVY_CALLS or short in HEAVY_CALLS:
                    labels.append(short)
                    continue
            if any(tok in name.lower() for tok in HEAVY_SUBSTR):
                labels.append(short)
                continue
            if short in ("_run_git", "_run_git_retry"):
                for verb in _git_heavy_verbs(node):
                    labels.append(f"{short}:{verb}")
    return labels


def _is_per_candidate_select(node: ast.AST) -> bool:
    """锁内 ``for`` 循环里按单个 id 重查候选的 SELECT。

    枚举已在锁外完成，锁内再对每个候选 ``WHERE id=?`` 重读字段会把 SQL 条数放大成
    候选数 × 每条查询的乘积（#7677）。``SELECT event_seq ... WHERE id=?`` 是认领成功
    后的固定单次回读，不在放大之列。
    """
    if (not isinstance(node, ast.Call)
            or _call_name(node).rsplit(".", 1)[-1] != "execute"):
        return False
    if not node.args:
        return False
    arg = node.args[0]
    if not isinstance(arg, ast.Constant) or not isinstance(arg.value, str):
        return False
    sql = " ".join(arg.value.lower().split())
    return ("select" in sql and "from agent_tasks" in sql
            and "where id=?" in sql
            and "select event_seq from" not in sql)


def _per_candidate_sql_labels(body: list[ast.stmt]) -> list[str]:
    """锁块内每个 ``for`` 循环体（含嵌套 if）里的逐候选 SELECT。"""
    labels: list[str] = []

    def _walk(node: ast.AST, in_for: bool):
        if isinstance(node, (ast.With, ast.AsyncWith)) and any(
                _is_release_expr(item.context_expr) for item in node.items):
            return
        if isinstance(node, ast.For):
            for child in node.body:
                _walk(child, True)
            return
        if in_for and _is_per_candidate_select(node):
            labels.append("per_candidate_sql")
        for child in ast.iter_child_nodes(node):
            _walk(child, in_for)

    for stmt in body:
        _walk(stmt, False)
    return labels


class _Visitor(ast.NodeVisitor):
    def __init__(self, rel: str):
        self.rel = rel
        self.stack: list[str] = []
        self.hits: Counter = Counter()

    def visit_FunctionDef(self, node: ast.FunctionDef):
        self.stack.append(node.name)
        self.generic_visit(node)
        self.stack.pop()

    visit_AsyncFunctionDef = visit_FunctionDef

    def _scan_with(self, node: ast.With | ast.AsyncWith):
        if any(_is_lock_expr(item.context_expr) for item in node.items):
            func = self.stack[-1] if self.stack else "<module>"
            for label in _heavy_labels(node.body):
                self.hits[f"{self.rel}::{func}::{label}"] += 1
            for label in _per_candidate_sql_labels(node.body):
                self.hits[f"{self.rel}::{func}::{label}"] += 1
        self.generic_visit(node)

    visit_With = _scan_with
    visit_AsyncWith = _scan_with


def collect() -> Counter:
    hits: Counter = Counter()
    for path in sorted(SRC.rglob("*.py")):
        rel = str(path.relative_to(REPO))
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (SyntaxError, UnicodeDecodeError) as e:
            print(f"skip unparsable {rel}: {e}", file=sys.stderr)
            continue
        v = _Visitor(rel)
        v.visit(tree)
        hits.update(v.hits)
    return hits


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--list", action="store_true", help="print all hits")
    ap.add_argument("--update-baseline", action="store_true")
    args = ap.parse_args()
    hits = collect()
    if args.list:
        for key, n in sorted(hits.items()):
            print(f"{n:4d}  {key}")
        return 0
    if args.update_baseline:
        BASELINE.parent.mkdir(parents=True, exist_ok=True)
        BASELINE.write_text(json.dumps(dict(sorted(hits.items())), indent=2) + "\n",
                            encoding="utf-8")
        print(f"baseline updated: {len(hits)} entries -> {BASELINE.relative_to(REPO)}")
        return 0
    baseline = json.loads(BASELINE.read_text(encoding="utf-8")) if BASELINE.exists() else {}
    new: list[str] = []
    for key, n in hits.items():
        allowed = int(baseline.get(key, 0) or 0)
        if n > allowed:
            new.append(f"{key} (now {n}, baseline {allowed})")
    if new:
        print("锁内重活新增（Issue #7651，禁止回归）：", file=sys.stderr)
        for item in sorted(new):
            print(f"  - {item}", file=sys.stderr)
        print("清理后可用 --update-baseline 收紧。", file=sys.stderr)
        return 1
    print(f"lock heavy ops gate OK ({len(hits)} tracked occurrences)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
