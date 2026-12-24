#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""新增指标可采集门禁（Issue #5993 C 档）。

规则：本次 diff **新增**的 Prometheus ``Counter`` 必须在某个 ``collect*``
函数（指标采样入口）里出现，否则注册了却永远没有样本，监控面板静默为空。

``--warn`` 为告警模式（先跑一周再阻断）。

用法：
    python scripts/check_metric_collectable.py --base origin/dev
    python scripts/check_metric_collectable.py --base origin/dev --warn
"""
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


def _unquote_git_path(path: str) -> str:
    if not (len(path) >= 2 and path[0] == '"' and path[-1] == '"'):
        return path
    inner = path[1:-1]
    escapes = {"n": "\n", "t": "\t", "r": "\r", '"': '"', "\\": "\\"}
    out: list[str] = []
    i = 0
    while i < len(inner):
        ch = inner[i]
        if ch != "\\" or i + 1 >= len(inner):
            out.append(ch)
            i += 1
            continue
        nxt = inner[i + 1]
        if nxt in escapes:
            out.append(escapes[nxt])
            i += 2
        elif nxt in "01234567" and i + 3 < len(inner):
            try:
                out.append(chr(int(inner[i + 1:i + 4], 8)))
                i += 4
            except ValueError:
                out.append(nxt)
                i += 2
        else:
            out.append(nxt)
            i += 2
    return "".join(out)


def _header_path(line: str, marker: str, prefix: str) -> str | None:
    if not line.startswith(marker):
        return None
    raw = line[len(marker):].strip()
    if raw == "/dev/null":
        return ""
    path = _unquote_git_path(raw)
    if path.startswith(prefix):
        return path[len(prefix):]
    return None


def added_blocks(diff_text: str) -> list[str]:
    """``src/`` 下 .py 新增行按 hunk 聚合的文本块。

    ``COUNTER_RE`` 的 ``\\s*`` 覆盖换行，故 hunk 内相邻新增行必须拼在一起才能命中
    跨行 ``Counter(`` 定义；拼接只能在单个 hunk 的连续新增行内进行：按文件或整段
    diff 拼接，或跨越 hunk 边界、删除行、上下文行拼接，都会把不同位置的新增行连成
    假定义。diff 文件头只认 ``--- a/``、``--- /dev/null``、``+++ b/``、
    ``+++ /dev/null``（含 git 引号路径），避免内容以 ``--`` 开头的删除行被误当文件头。
    """
    blocks: list[str] = []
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
    """返回所有 ``collect*`` 函数源码块（AST 行号切分，语法错误时降级空）。"""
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
    """name 是否在任一源文件的 collect* 函数里出现（采样样本存在）。"""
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
    """解析可审计的默认基线（Issue #5993 QA Required），解析不到返回空串。

    禁止静默回退 ``HEAD~1``：那只会审最后一个提交，新增 Counter 若在前面的提交
    里注册、却没在 collect* 采样，门禁会静默放行。
    """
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
    except Exception as e:  # noqa: BLE001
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
