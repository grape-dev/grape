#!/usr/bin/env python3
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
REGISTERED_UNDECIDED_RE = re.compile(r'来源\s*=?\s*五源登记.*<\s*undecided\b[^>]*>', re.I)
PENDING_SECTION_RE = re.compile(r'pending|待决策|待定', re.I)
NON_PENDING_SECTION_RE = re.compile(
    r'source[\s-]*backed|not\s+pending|已定案|非待决策|非退避', re.I)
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

DEVICE_GOVERNED_FILES = (
    "src/domains/runtime/routes/runtime.py",
)

DEVICE_GOVERNED_PREFIXES = (
    "src/domains/runtime/agents/",
    "src/domains/runtime/engine/",
)


def is_governed(path: str) -> bool:
    norm = path.replace("\\", "/")
    if norm.startswith("./"):
        norm = norm[2:]
    return (norm in GOVERNED_FILES
            or norm in DEVICE_GOVERNED_FILES
            or norm.startswith(DEVICE_GOVERNED_PREFIXES))


def governed_files(root: str | Path = ".") -> list[str]:
    root = Path(root)
    files: list[str] = list(GOVERNED_FILES)
    for prefix in DEVICE_GOVERNED_PREFIXES:
        base = root / prefix.rstrip("/")
        if base.is_dir():
            files.extend(str(p.relative_to(root)).replace("\\", "/")
                         for p in sorted(base.rglob("*.py")))
    files.extend(f for f in DEVICE_GOVERNED_FILES if (root / f).exists())
    seen = set()
    ordered = []
    for f in files:
        if f not in seen:
            seen.add(f)
            ordered.append(f)
    return ordered


def analyze_text(text: str) -> dict:
    lines = text.splitlines()
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(text).readline))
    except (tokenize.TokenError, IndentationError):
        return {"issue_refs": [], "undecided": [], "long_blocks": []}
    comments = [t for t in tokens if t.type == tokenize.COMMENT]
    issue_refs = []
    undecided = []
    undecided_registered = []
    comment_only_rows = set()
    for t in comments:
        row = t.start[0]
        if ISSUE_RE.search(t.string):
            issue_refs.append(row)
        if UNDECIDED_RE.search(t.string):
            undecided.append(row)
            if REGISTERED_UNDECIDED_RE.search(t.string):
                undecided_registered.append(row)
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
    return {"issue_refs": issue_refs, "undecided": undecided,
            "undecided_registered": undecided_registered, "long_blocks": long_blocks}


def _norm_path(path: str) -> str:
    norm = path.replace("\\", "/")
    if norm.startswith("./"):
        norm = norm[2:]
    return norm


PENDING_LEDGER_GLOB = "docs/issue-*/pending-values.md"
LEDGER_PATH_RE = re.compile(r"`((?:src|scripts|configs)/[^`\s]+)`")


def _pending_table_text(text: str) -> str:
    """Keep only markdown table rows under pending-value headings of a ledger."""
    rows: list[str] = []
    headings: list[tuple[int, str]] = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            level = len(stripped) - len(stripped.lstrip("#"))
            headings = [h for h in headings if h[0] < level]
            headings.append((level, stripped))
            continue
        if not stripped.startswith("|") or not headings:
            continue
        chain = " ".join(h for _, h in headings)
        if NON_PENDING_SECTION_RE.search(chain):
            continue
        if not PENDING_SECTION_RE.search(chain):
            continue
        rows.append(line)
    return "\n".join(rows)


def registered_undecided_paths(root: str | Path = ".") -> set[str]:
    """Paths whose <undecided> line comments are registered in a pending-values ledger."""
    root = Path(root)
    paths: set[str] = set()
    for ledger in sorted(root.glob(PENDING_LEDGER_GLOB)):
        for match in LEDGER_PATH_RE.finditer(_pending_table_text(_read(ledger))):
            paths.add(_norm_path(match.group(1)))
    return paths


def counts(text: str, registered_undecided: bool = False) -> dict:
    a = analyze_text(text)
    undecided = a["undecided"]
    registered_rows = a.get("undecided_registered", [])
    if registered_undecided:
        undecided = [row for row in undecided if row not in registered_rows]
        registered = len(registered_rows)
    else:
        registered = 0
    result = {
        "issue_refs": len(a["issue_refs"]),
        "undecided": len(undecided),
        "long_blocks": len(a["long_blocks"]),
    }
    if registered:
        result["undecided_registered"] = registered
    return result


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""


def analyze_files(root: str | Path, files: list[str]) -> dict:
    root = Path(root)
    registered = registered_undecided_paths(root)
    return {f: counts(_read(root / f), _norm_path(f) in registered) for f in files}


def evaluate(current: dict, baseline: dict | None = None) -> list[dict]:
    violations = []
    for path, cur in current.items():
        if is_governed(path):
            for rule in ("issue_refs", "undecided", "long_blocks"):
                if cur.get(rule, 0) > 0:
                    violations.append({"path": path, "rule": rule,
                                       "current": cur[rule], "baseline": 0,
                                       "reason": "governed file must stay at zero"})
            continue
        base = (baseline or {}).get(path, {})
        for rule in ("issue_refs", "undecided", "long_blocks"):
            allowed = base.get(rule, 0)
            if rule == "issue_refs" and path.replace("\\", "/").startswith("tests/"):
                continue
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
        current = analyze_files(".", governed_files("."))
        return {"mode": "governed", "current": current, "baseline": {},
                "violations": evaluate(current, {})}
    files = changed_python_files(base, head)
    current = {}
    baseline = {}
    registered_paths = registered_undecided_paths(".")
    for f in files:
        p = Path(f)
        if not p.exists():
            continue
        registered = _norm_path(f) in registered_paths
        current[f] = counts(_read(p), registered)
        old = _git("show", f"{base}:{f}")
        if old:
            baseline[f] = counts(old, registered)
        else:
            baseline[f] = {"issue_refs": 0, "undecided": 0, "long_blocks": 0}
    return {"mode": "diff", "base": base, "current": current, "baseline": baseline,
            "violations": evaluate(current, baseline)}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Runtime comment hygiene soft gate")
    ap.add_argument("--base", default=None)
    ap.add_argument("--head", default="HEAD")
    ap.add_argument("--root", default=".")
    args = ap.parse_args(argv)
    base = args.base if args.base is not None else _default_base()
    if args.root != ".":
        current = analyze_files(args.root, governed_files(args.root))
        result = {"mode": "governed", "current": current, "baseline": {},
                  "violations": evaluate(current, {})}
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
