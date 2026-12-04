#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""改动规模门禁（Issue #5993 C 档）。

规则（Spec）：
- 单个**新增文件** > 400 行 → 拒绝（避免把整块实现塞进一个文件）；
- 本次 diff 总改动（新增 + 删除）> 800 行 → 拒绝（大改必须拆批，便于审查）。

默认按 ``base...HEAD`` 取数；``--warn`` 为告警模式（先跑一周再阻断），
真实退出码始终在 stderr/ stdout 里显式打印。

用法：
    python scripts/check_change_size.py --base origin/dev
    python scripts/check_change_size.py --base origin/dev --warn
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys

NEW_FILE_LIMIT = 400
TOTAL_LIMIT = 800


def parse_numstat(text: str) -> list[dict]:
    rows = []
    for line in (text or "").splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        added, deleted, path = parts[0], parts[1], "\t".join(parts[2:])
        rows.append({
            "path": path,
            "added": int(added) if added.isdigit() else 0,
            "deleted": int(deleted) if deleted.isdigit() else 0,
        })
    return rows


def parse_name_status(text: str) -> set[str]:
    new_files = set()
    for line in (text or "").splitlines():
        parts = line.split("\t")
        if len(parts) >= 2 and parts[0].startswith("A"):
            new_files.add(parts[-1])
    return new_files


def evaluate(numstat_text: str, name_status_text: str = "",
             new_file_limit: int = NEW_FILE_LIMIT,
             total_limit: int = TOTAL_LIMIT) -> dict:
    rows = parse_numstat(numstat_text)
    new_files = parse_name_status(name_status_text)
    violations: list[dict] = []
    total = 0
    for row in rows:
        total += row["added"] + row["deleted"]
        if row["path"] in new_files and row["added"] > new_file_limit:
            violations.append({
                "kind": "new-file-too-large",
                "path": row["path"],
                "lines": row["added"],
                "limit": new_file_limit,
                "message": (f"新增文件 {row['path']} 有 {row['added']} 行，"
                            f"超过 {new_file_limit} 行上限"),
            })
    if total > total_limit:
        violations.append({
            "kind": "total-change-too-large",
            "lines": total,
            "limit": total_limit,
            "message": f"本次总改动 {total} 行，超过 {total_limit} 行上限",
        })
    return {"total": total, "new_files": sorted(new_files), "violations": violations}


def _git(*args: str) -> str:
    proc = subprocess.run(["git", *args], capture_output=True, text=True)
    if proc.returncode != 0:
        return ""
    return proc.stdout


def collect(base: str = "", head: str = "HEAD") -> dict:
    """读取 git diff；base 无效时回退 HEAD~1（仅用于本地/无 PR 场景）。"""
    ranges = []
    if base:
        ranges.append(f"{base}...{head}")
    ranges.append(f"{head}~1...{head}")
    last = None
    for rng in ranges:
        numstat = _git("diff", "--numstat", rng)
        status = _git("diff", "--name-status", rng)
        if numstat or status:
            return evaluate(numstat, status)
        last = rng
    raise RuntimeError(f"无法读取 git diff（尝试范围 {ranges}，最后 {last}）")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="改动规模门禁")
    ap.add_argument("--base", default=os.environ.get("GRAPE_PR_DIFF", ""),
                    help="比较基线（如 origin/dev）；缺省 HEAD~1")
    ap.add_argument("--head", default="HEAD")
    ap.add_argument("--new-file-limit", type=int, default=NEW_FILE_LIMIT)
    ap.add_argument("--total-limit", type=int, default=TOTAL_LIMIT)
    ap.add_argument("--warn", action="store_true", help="告警模式：只打印不阻断")
    args = ap.parse_args(argv)

    try:
        result = collect(args.base, args.head)
    except Exception as e:  # noqa: BLE001
        print(f"check-change-size: 无法计算 diff：{e}", file=sys.stderr)
        return 0 if args.warn else 1

    violations = result["violations"]
    limits = (f"新增文件≤{args.new_file_limit} 行，总改动≤{args.total_limit} 行")
    if not violations:
        print(f"check-change-size: OK（总改动 {result['total']} 行；{limits}）")
        return 0
    prefix = "WARN" if args.warn else "FAIL"
    for v in violations:
        print(f"[{prefix}] {v['message']}", file=sys.stderr)
    print(f"check-change-size: {len(violations)} 处超限（总改动 {result['total']} 行；{limits}）",
          file=sys.stderr)
    return 0 if args.warn else 1


if __name__ == "__main__":
    sys.exit(main())
