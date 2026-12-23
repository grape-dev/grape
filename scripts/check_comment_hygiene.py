#!/usr/bin/env python3
"""Soft gate for runtime comment hygiene rules.

Rules (line comments only, docstrings excluded):
1. no Issue references in line comments;
2. no <undecided> in line comments;
3. no contiguous comment-only blocks of >=10 lines.
"""
from __future__ import annotations

import argparse
import io
import os
import re
import subprocess
import sys
import tokenize
from pathlib import Path

ISSUE_RE = re.compile(r'\b(?:Issue|issue|PR|QA)\s*#?\s*\d+|(?<![\w#])#\d{2,}(?!\d)')
UNDECIDED_RE = re.compile(r'<\s*undecided\b[^>]*>', re.I)
LONG_BLOCK_MIN = 10

GOVERNED_FILES = (
    "src/domains/runtime/engine/service.py",
    "src/domains/runtime/pipeline/event_pipeline.py",
    "src/domains/runtime/engine/repogit.py",
    "src/domains/runtime/a2a_dispatch.py",
    "src/domains/runtime/routes/webhook.py",
    "src/domains/runtime/routes/events.py",
    "src/domains/runtime/event_store.py",
)


def analyze_text(text: str) -> dict:
    lines = text.splitlines()
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(text).readline))
    except (tokenize.TokenError, IndentationError):
        return {"issue_refs": [], "undecided": [], "long_blocks": []}
    comments = [t for t in tokens if t.type == tokenize.COMMENT]
    issue_refs = []
    undecided = []
    comment_only_rows = set()
    for t in comments:
        row = t.start[0]
        if ISSUE_RE.search(t.string):
            issue_refs.append(row)
        if UNDECIDED_RE.search(t.string):
            undecided.append(row)
        if lines[row - 1].strip().startswith("#"):
            comment_only_rows.add(row)
    long_blocks = []
    i = 1
    n = len(lines)
    while i <= n:
        if i in comment_only_rows:
            j = i
            while j + 1 <= n and (j + 1) in comment_only_rows:
                j += 1
            if j - i + 1 >= LONG_BLOCK_MIN:
                long_blocks.append((i, j))
            i = j + 1
        else:
            i += 1
    return {"issue_refs": issue_refs, "undecided": undecided, "long_blocks": long_blocks}


def counts(text: str) -> dict:
    a = analyze_text(text)
    return {
        "issue_refs": len(a["issue_refs"]),
        "undecided": len(a["undecided"]),
        "long_blocks": len(a["long_blocks"]),
    }


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""


def analyze_files(root: str | Path, files: list[str]) -> dict:
    root = Path(root)
    return {f: counts(_read(root / f)) for f in files}


def evaluate(current: dict, baseline: dict | None = None,
             governed: tuple[str, ...] = GOVERNED_FILES) -> list[dict]:
    violations = []
    for path, cur in current.items():
        if path in governed:
            for rule in ("issue_refs", "undecided", "long_blocks"):
                if cur.get(rule, 0) > 0:
                    violations.append({"path": path, "rule": rule,
                                       "current": cur[rule], "baseline": 0,
                                       "reason": "governed file must stay at zero"})
            continue
        base = (baseline or {}).get(path, {})
        for rule in ("issue_refs", "undecided", "long_blocks"):
            allowed = base.get(rule, 0)
            if cur.get(rule, 0) > allowed:
                violations.append({"path": path, "rule": rule,
                                   "current": cur[rule], "baseline": allowed,
                                   "reason": "violation count increased"})
    return violations


def _git(*args: str) -> str:
    proc = subprocess.run(["git", *args], capture_output=True, text=True)
    return proc.stdout if proc.returncode == 0 else ""


def _ref_exists(ref: str) -> bool:
    return bool(_git("rev-parse", "--verify", "--quiet", ref).strip())


def _default_base() -> str:
    for env in ("GRAPE_WORK_BRANCH", "GITHUB_BASE_REF"):
        name = (os.environ.get(env) or "").strip()
        if not name:
            continue
        ref = name if name.startswith(("origin/", "refs/")) else f"origin/{name}"
        if _ref_exists(ref):
            return ref
    origin_head = _git("symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD").strip()
    if origin_head and _ref_exists(origin_head):
        return origin_head
    return ""


def changed_python_files(base: str, head: str = "HEAD") -> list[str]:
    out = _git("diff", "--name-only", f"{base}...{head}", "--", "*.py")
    return [line.strip() for line in out.splitlines() if line.strip()]


def collect(base: str = "", head: str = "HEAD") -> dict:
    if not base:
        current = analyze_files(".", list(GOVERNED_FILES))
        return {"mode": "governed", "current": current, "baseline": {},
                "violations": evaluate(current, {}, GOVERNED_FILES)}
    files = changed_python_files(base, head)
    current = {}
    baseline = {}
    for f in files:
        p = Path(f)
        if not p.exists():
            continue
        current[f] = counts(_read(p))
        old = _git("show", f"{base}:{f}")
        baseline[f] = counts(old) if old else {"issue_refs": 0, "undecided": 0, "long_blocks": 0}
    return {"mode": "diff", "base": base, "current": current, "baseline": baseline,
            "violations": evaluate(current, baseline, GOVERNED_FILES)}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Runtime comment hygiene soft gate")
    ap.add_argument("--base", default=None)
    ap.add_argument("--head", default="HEAD")
    ap.add_argument("--root", default=".")
    args = ap.parse_args(argv)
    base = args.base if args.base is not None else _default_base()
    if args.root != ".":
        current = analyze_files(args.root, list(GOVERNED_FILES))
        result = {"mode": "governed", "current": current, "baseline": {},
                  "violations": evaluate(current, {}, GOVERNED_FILES)}
    else:
        result = collect(base, args.head)
    if not result["violations"]:
        print(f"check-comment-hygiene: OK ({result['mode']})")
        return 0
    for v in result["violations"]:
        print(f"[FAIL] {v['path']}: {v['rule']} current={v['current']} "
              f"baseline={v['baseline']} ({v['reason']})", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
