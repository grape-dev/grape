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


def _unquote_git_path(path: str) -> str:
    """还原 git 给含特殊字符的路径加的 C 风格引号与转义。

    git 的八进制转义是**字节**（``"b/src/\\344\\270\\255.py"`` 即 UTF-8 的 ``中``），
    所以先拼字节再整体按 UTF-8 解码；逐个 ``chr(int(oct, 8))`` 会得到 ``ä¸­`` 这类
    乱码，路径比较就永远对不上了。
    """
    if not (len(path) >= 2 and path[0] == '"' and path[-1] == '"'):
        return path
    inner = path[1:-1]
    escapes = {"n": b"\n", "t": b"\t", "r": b"\r", '"': b'"', "\\": b"\\"}
    out = bytearray()
    i = 0
    while i < len(inner):
        ch = inner[i]
        if ch != "\\" or i + 1 >= len(inner):
            out.extend(ch.encode("utf-8", "surrogateescape"))
            i += 1
            continue
        nxt = inner[i + 1]
        if nxt in escapes:
            out.extend(escapes[nxt])
            i += 2
        elif nxt in "01234567" and i + 3 < len(inner):
            try:
                out.append(int(inner[i + 1:i + 4], 8))
                i += 4
            except ValueError:
                out.extend(nxt.encode("utf-8", "surrogateescape"))
                i += 2
        else:
            out.extend(nxt.encode("utf-8", "surrogateescape"))
            i += 2
    return bytes(out).decode("utf-8", "surrogateescape")


def _header_path(line: str, marker: str, prefix: str) -> str | None:
    """diff 文件头里抽出仓库内路径。

    返回 ``None`` 表示「不是本门禁认的文件头」（前缀对不上，例如 ``--- a.txt``、
    或内容行恰好以 ``--- `` 开头），调用方据此不要把当前文件重置掉；返回空串表示
    文件头合法但指向 ``/dev/null``（新增/删除的另一侧），当前文件同样置空。
    """
    if not line.startswith(marker):
        return None
    raw = line[len(marker):].strip()
    if raw == "/dev/null":
        return ""
    path = _unquote_git_path(raw)
    if path.startswith(prefix):
        return path[len(prefix):]
    return None


def added_lines(diff_text: str) -> list[str]:
    """``src/`` 下 .py 的新增行，按 hunk 内连续新增行聚合成文本块。

    ``COUNTER_RE`` 的 ``\\s*`` 覆盖换行，所以跨行写法的 ``Counter(`` 必须把相邻
    两行拼在一起才命中；而拼接只能在单个 hunk 的连续新增行内进行——跨 hunk、
    跨删除行/上下文行拼接会把不同位置的新增行连成假定义。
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
    for block in added_lines(diff_text):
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
    if not base:
        print("check-metric-collectable: SKIP（未指定 --base，且无法从 GRAPE_PR_DIFF / "
              "GRAPE_WORK_BRANCH / GITHUB_BASE_REF / origin HEAD 解析基线）——"
              "没有基线就没有「新增行」可比，这不等于通过；CI 必须显式给出 PR base",
              file=sys.stderr)
        return 0
    try:
        result = collect(base, args.head, args.root)
    except Exception as e:
        # 有基线却算不出 diff 是硬错误：不能把「算不出来」当成「算出来是干净的」，
        # 所以 --warn 也不放行（--warn 只降级判定结果，不掩盖门禁本身失效）。
        print(f"check-metric-collectable: 无法计算 diff：{e}", file=sys.stderr)
        return 1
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
