#!/usr/bin/env python3
from __future__ import annotations

import argparse
import ast
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SRC = REPO / "src"
BASELINE = REPO / "configs" / "db_lock_external_io_baseline.json"

LOCK_NAMES = {
    "db_lock", "_db_lock",
    "_repo_lock", "_build_lock", "_crossproc_lock", "_A2A_DRAIN_LOCK",
}
IO_VAR_NAMES = frozenset({"client", "_client", "vcs", "_vcs", "vcs_client"})

EXTRA_LOCK_ALIASES = {
    "src/domains/mgmt/pipeline_config.py": {"lock"},
}

LOCAL_ONLY_ALLOWLIST = frozenset({
    "ensure_notify_outbox_schema",
    "list_vcs_platforms",
    "_get_gitcode_user_by_user_id",
    "_mgmt_alerts.mapped_feishu_user_ids",
    "_policy.in_notify_window",
    "_policy.parse_notify_window",
    "_accounts.bind_feishu_mapping_row",
})

EXTERNAL_IO_TOKENS = (
    "notify", "vcs", "gitcode", "github", "gitlab", "feishu", "dingtalk",
    "wecom", "slack", "telegram", "webhook", "urlopen", "requests", "httpx",
    "aiohttp", "subprocess", "_client",
)


def _file_lock_aliases(tree: ast.AST, rel: str) -> set[str]:
    aliases = set(LOCK_NAMES) | set(EXTRA_LOCK_ALIASES.get(rel, set()))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for a in node.names:
                if a.name in LOCK_NAMES:
                    aliases.add(a.asname or a.name)
        elif isinstance(node, ast.Assign):
            val = node.value
            is_lock = ((isinstance(val, ast.Name) and val.id in LOCK_NAMES)
                       or (isinstance(val, ast.Attribute) and val.attr in LOCK_NAMES))
            if is_lock:
                for tgt in node.targets:
                    if isinstance(tgt, ast.Name):
                        aliases.add(tgt.id)
    return aliases


def _call_name(node: ast.Call) -> str:
    f = node.func
    if isinstance(f, ast.Name):
        return f.id
    parts: list[str] = []
    cur: ast.AST = f
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
    elif isinstance(cur, ast.Call):
        parts.append("<call>")
    return ".".join(reversed(parts))


DB_LOCAL_METHODS = frozenset({
    "fetchone", "fetchall", "fetchmany", "fetch", "execute", "executemany",
    "cursor", "close", "commit", "rollback", "description", "rowcount",
})


def _is_external_io(name: str, io_vars: frozenset[str] = frozenset()) -> bool:
    if name in LOCAL_ONLY_ALLOWLIST:
        return False
    parts = name.split(".")
    if parts[-1] in DB_LOCAL_METHODS:
        return False
    if io_vars and parts[0] in io_vars:
        return True
    low = name.lower()
    return any(tok in low for tok in EXTERNAL_IO_TOKENS)


def _is_client_factory(name: str) -> bool:
    last = name.rsplit(".", 1)[-1].lower()
    return last.endswith("client") or last in ("get_vcs", "vcs")


def _file_io_aliases(tree: ast.AST) -> frozenset[str]:
    names: set[str] = set(IO_VAR_NAMES)
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
            if _is_client_factory(_call_name(node.value)):
                for tgt in node.targets:
                    if isinstance(tgt, ast.Name):
                        names.add(tgt.id)
    return frozenset(names)


class _Scanner(ast.NodeVisitor):

    def __init__(self, path: str, lock_aliases: set[str],
                 io_vars: frozenset[str] = IO_VAR_NAMES,
                 stmt_pos: dict[int, tuple[list, int]] | None = None) -> None:
        self.path = path
        self.lock_aliases = lock_aliases
        self.io_vars = io_vars
        self.stmt_pos = stmt_pos or {}
        self.scope: list[str] = []
        self.violations: list[dict] = []

    def _is_lock_expr(self, node: ast.AST) -> bool:
        if isinstance(node, ast.Name):
            return node.id in self.lock_aliases
        if isinstance(node, ast.Attribute):
            return node.attr in self.lock_aliases
        if isinstance(node, ast.Call):
            return self._is_lock_expr(node.func)
        return False

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_With(self, node: ast.With) -> None:
        locked = any(self._is_lock_expr(item.context_expr) for item in node.items)
        if locked:
            body_calls: list[tuple[str, int]] = []
            for stmt in node.body:
                self._collect(stmt, body_calls)
            self._report(body_calls)
        self.generic_visit(node)

    def visit_Try(self, node: ast.Try) -> None:
        released = _released_aliases(node.finalbody, self.lock_aliases)
        if released:
            armed: set[str] = set()
            pos = self.stmt_pos.get(id(node))
            if pos is not None:
                block, idx = pos
                for prev in block[:idx]:
                    armed |= _acquire_aliases(prev, released)
            for stmt in node.body:
                armed |= _acquire_aliases(stmt, released)
            if armed:
                body_calls: list[tuple[str, int]] = []
                for stmt in list(node.body) + list(node.orelse):
                    self._collect(stmt, body_calls)
                for handler in node.handlers:
                    for stmt in handler.body:
                        self._collect(stmt, body_calls)
                self._report(body_calls)
        self.generic_visit(node)

    def _report(self, body_calls: list[tuple[str, int]]) -> None:
        for name, lineno in body_calls:
            if _is_external_io(name, self.io_vars):
                self.violations.append({
                    "file": self.path,
                    "function": self.scope[-1] if self.scope else "<module>",
                    "lineno": lineno,
                    "call": name,
                })

    def _collect(self, node: ast.AST, out: list[tuple[str, int]]) -> None:
        stack: list[ast.AST] = [node]
        while stack:
            cur = stack.pop()
            if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                continue
            if isinstance(cur, ast.Call):
                name = _call_name(cur)
                if name:
                    out.append((name, getattr(cur, "lineno", 0)))
            stack.extend(ast.iter_child_nodes(cur))


def _statement_blocks(tree: ast.AST) -> dict[int, tuple[list, int]]:
    pos: dict[int, tuple[list, int]] = {}
    for node in ast.walk(tree):
        for field in ("body", "orelse", "finalbody"):
            block = getattr(node, field, None)
            if isinstance(block, list) and all(isinstance(s, ast.stmt) for s in block):
                for idx, stmt in enumerate(block):
                    pos[id(stmt)] = (block, idx)
    return pos


def _lock_receiver(func: ast.expr, aliases: set[str]) -> str:
    if not isinstance(func, ast.Attribute):
        return ""
    base = func.value
    if isinstance(base, ast.Name) and base.id in aliases:
        return base.id
    if isinstance(base, ast.Attribute) and base.attr in aliases:
        return base.attr
    return ""


def _acquire_aliases(node: ast.AST, aliases: set[str]) -> set[str]:
    out: set[str] = set()
    for cur in ast.walk(node):
        if isinstance(cur, ast.Call) and getattr(cur.func, "attr", "") == "acquire":
            name = _lock_receiver(cur.func, aliases)
            if name:
                out.add(name)
    return out


def _released_aliases(stmts: list[ast.stmt], aliases: set[str]) -> set[str]:
    out: set[str] = set()
    for stmt in stmts:
        for cur in ast.walk(stmt):
            if isinstance(cur, ast.Call) and getattr(cur.func, "attr", "") == "release":
                name = _lock_receiver(cur.func, aliases)
                if name:
                    out.add(name)
    return out


def _dedupe(violations: list[dict]) -> list[dict]:
    seen: set[tuple[int, str]] = set()
    out: list[dict] = []
    for v in violations:
        key = (int(v.get("lineno") or 0), str(v.get("call") or ""))
        if key in seen:
            continue
        seen.add(key)
        out.append(v)
    return out


def scan_source(rel: str, source: str) -> list[dict]:
    tree = ast.parse(source)
    scanner = _Scanner(rel, _file_lock_aliases(tree, rel), _file_io_aliases(tree),
                       _statement_blocks(tree))
    scanner.visit(tree)
    return _dedupe(scanner.violations)


def scan_file(path: Path) -> list[dict]:
    rel = path.relative_to(REPO).as_posix()
    try:
        source = path.read_text(encoding="utf-8")
        return scan_source(rel, source)
    except (SyntaxError, UnicodeDecodeError) as e:
        print(f"[skip] {rel}: {e}", file=sys.stderr)
        return []


def scan_tree(root: Path = SRC) -> list[dict]:
    found: list[dict] = []
    for path in sorted(root.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        found.extend(scan_file(path))
    return found


def _key(v: dict) -> str:
    return f"{v['file']}:{v['function']}:{v['call']}"


def load_baseline() -> dict[str, int]:
    if not BASELINE.exists():
        return {}
    try:
        raw = json.loads(BASELINE.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}
    counts = raw.get("counts") or {}
    return {str(k): int(v) for k, v in counts.items()} if isinstance(counts, dict) else {}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="db_lock 内不得做外部 IO（Issue #4295 门禁）")
    ap.add_argument("--list", action="store_true", help="打印全部命中明细")
    ap.add_argument("--update-baseline", action="store_true", help="用当前命中重写基线（收紧用）")
    args = ap.parse_args(argv)

    violations = scan_tree()
    counts: dict[str, int] = {}
    for v in violations:
        counts[_key(v)] = counts.get(_key(v), 0) + 1

    if args.list:
        for v in violations:
            print(f"{v['file']}:{v['lineno']} {v['function']} -> {v['call']}")
        print(f"total={len(violations)}")

    if args.update_baseline:
        BASELINE.parent.mkdir(parents=True, exist_ok=True)
        BASELINE.write_text(json.dumps(
            {"issue": 4295, "counts": dict(sorted(counts.items()))},
            ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"baseline updated: {BASELINE.relative_to(REPO)} ({len(counts)} entries)")
        return 0

    baseline = load_baseline()
    regressions = [k for k, n in counts.items() if n > baseline.get(k, 0)]
    if regressions:
        print("FAIL: db_lock 临界区内出现外部 IO（Issue #4295 门禁）——"
              "把远程/通知调用移到 with db_lock 之外（锁内取快照 → 锁外 IO → 短写回）:")
        for k in sorted(regressions):
            print(f"  +{counts[k] - baseline.get(k, 0)} {k}")
        for v in violations:
            if _key(v) in regressions:
                print(f"    {v['file']}:{v['lineno']} in {v['function']}: {v['call']}()")
        return 1

    tightened = [k for k, n in baseline.items() if n > counts.get(k, 0)]
    if tightened:
        print("OK（基线可收紧：" + ", ".join(sorted(tightened)) + " → 建议 --update-baseline）")
    elif not violations:
        print("OK: db_lock 临界区内无外部 IO（0 处命中）")
    else:
        print(f"OK: 无锁内外部 IO 新增（当前命中 {len(violations)} 处，均在基线内）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
