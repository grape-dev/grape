#!/usr/bin/env python3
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
GIT_HEAVY_VERBS = ("fetch", "rebase", "clone", "push", "pull",
                   "reset", "checkout", "am", "format-patch", "cherry-pick", "clean")
_FETCH_HELPERS = {"_refresh_baseline_ref", "_branch_vs_baseline"}


def _fetch_disabled(node: ast.Call) -> bool:
    for kw in node.keywords:
        if kw.arg == "fetch" and isinstance(kw.value, ast.Constant) \
                and kw.value.value is False:
            return True
    return False


def _prefetch_retry(node: ast.Call) -> bool:
    for kw in node.keywords:
        if kw.arg != "fetch":
            continue
        if (isinstance(kw.value, ast.UnaryOp) and isinstance(kw.value.op, ast.Not)
                and isinstance(kw.value.operand, ast.Name)
                and kw.value.operand.id == "_base_prefetched"):
            return True
    return False


def _base_ref_visible_fetch(node: ast.Call) -> bool:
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
                labels.append(f"{short}:prefetch_retry")
                continue
            if short in _FETCH_HELPERS and _base_ref_visible_fetch(node):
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
        rel = path.relative_to(REPO).as_posix()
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
