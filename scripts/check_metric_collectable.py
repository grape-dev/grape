#!/usr/bin/env python3
from __future__ import annotations

import argparse
import ast
import os
import re
import subprocess
import sys
from pathlib import Path

COUNTER_RE = re.compile(r"\bCounter\s*\(\s*[\"']([^\"']+)[\"']")
COLLECT_NAME_RE = re.compile(r"^collect", re.IGNORECASE)


def added_lines(diff_text: str) -> list[str]:
    lines = []
    current = ""
    pending: list[str] = []

    def flush() -> None:
        if pending:
            blocks.append("\n".join(pending))
            pending.clear()

    for line in (diff_text or "").splitlines():
        if line.startswith("diff --git "):
            flush()
            current = ""
            continue
        if line.startswith("--- "):
            old_path = _header_path(line, "--- ", "a/")
            if old_path is not None:
                flush()
                current = ""
                continue
        if line.startswith("+++ "):
            new_path = _header_path(line, "+++ ", "b/")
            if new_path is not None:
                flush()
                current = new_path
                continue
        if line.startswith("@@"):
            flush()
            continue
        if line.startswith("+") and current.startswith("src/") and current.endswith(".py"):
            pending.append(line[1:])
        else:
            flush()
    flush()
    return blocks


def new_counter_names(diff_text: str) -> list[str]:
    names = []
    for block in added_blocks(diff_text):
        names.extend(COUNTER_RE.findall(block))
    return sorted(set(names))


def _collect_blocks(text: str) -> list[str]:
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []
    lines = text.splitlines()
    blocks = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if not COLLECT_NAME_RE.search(node.name):
            continue
        start = node.lineno - 1
        end = getattr(node, "end_lineno", start + 1)
        blocks.append("\n".join(lines[start:end]))
    return blocks


def iter_python_files(root: str | Path):
    root = Path(root)
    for p in root.rglob("*.py"):
        if "__pycache__" in p.parts:
            continue
        yield p


def is_collectable(name: str, sources) -> bool:
    if isinstance(sources, str):
        sources = [sources]
    token_re = re.compile(r"(?<![\w.])" + re.escape(name) + r"(?![\w])")
    for text in sources:
        for block in _collect_blocks(text):
            if token_re.search(block):
                return True
    return False


def check_names(names: list[str], root: str | Path = "src") -> list[str]:
    texts = []
    for p in iter_python_files(root):
        try:
            texts.append(p.read_text(encoding="utf-8", errors="ignore"))
        except OSError:
            continue
    return [n for n in names if not is_collectable(n, texts)]


def _git(*args: str) -> str:
    proc = subprocess.run(["git", *args], capture_output=True, text=True)
    return proc.stdout if proc.returncode == 0 else ""


def _ref_exists(ref: str) -> bool:
    return bool(_git("rev-parse", "--verify", "--quiet", ref).strip())


def _default_base() -> str:
    explicit = (os.environ.get("GRAPE_PR_DIFF") or "").strip()
    if explicit:
        return explicit
    for env in ("GRAPE_WORK_BRANCH", "GITHUB_BASE_REF"):
        name = (os.environ.get(env) or "").strip()
        if not name:
            continue
        ref = name if name.startswith("origin/") else f"origin/{name}"
        if _ref_exists(ref):
            return ref
    origin_head = _git("symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD").strip()
    if origin_head and _ref_exists(origin_head):
        return origin_head
    return ""


def collect(base: str = "", head: str = "HEAD", root: str = "src") -> dict:
    if not base:
        raise RuntimeError("无可比基线（未指定 --base 且无法从 GRAPE_WORK_BRANCH/"
                           "GITHUB_BASE_REF/origin HEAD 解析）")
    rng = f"{base}...{head}"
    diff = _git("diff", "--unified=0", rng)
    names = new_counter_names(diff)
    missing = check_names(names, root)
    return {"new_counters": names, "missing": missing}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="新增 Counter 必须在 collect() 出现样本")
    ap.add_argument("--base", default=None,
                    help="比较基线（如 origin/dev）；缺省自动解析，解析不到则显式报错")
    ap.add_argument("--head", default="HEAD")
    ap.add_argument("--root", default="src")
    ap.add_argument("--warn", action="store_true", help="告警模式：只打印不阻断")
    args = ap.parse_args(argv)

    base = args.base or _default_base()
    try:
        result = collect(base, args.head, args.root)
    except Exception as e:
        print(f"check-metric-collectable: 无法计算 diff：{e}", file=sys.stderr)
        return 0 if args.warn else 1
    if not result["new_counters"]:
        print("check-metric-collectable: OK（本次无新增 Counter）")
        return 0
    if not result["missing"]:
        print(f"check-metric-collectable: OK（{len(result['new_counters'])} 个新增 Counter 均有采集样本）")
        return 0
    prefix = "WARN" if args.warn else "FAIL"
    for name in result["missing"]:
        print(f"[{prefix}] 新增 Counter {name!r} 未在任何 collect* 函数中出现样本",
              file=sys.stderr)
    return 0 if args.warn else 1


if __name__ == "__main__":
    sys.exit(main())
