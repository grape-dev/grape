#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""改动规模门禁（Issue #5993 C 档）。

规则（Spec）：
- 单个**新增文件**超过新增文件阈值 → 拒绝（避免把整块实现塞进一个文件）；
- 本次 diff 总改动（新增 + 删除）超过总改动阈值 → 拒绝（大改必须拆批，便于审查）。

阈值是**未决数值**（见 ``docs/issue-5993/pending-values.md``）：默认未配置
（``None``）时对应检查不启用、不硬拦；需要阻断时用 ``--new-file-limit`` /
``--total-limit`` 或 env ``GRAPE_CHANGE_SIZE_NEW_FILE_LIMIT`` /
``GRAPE_CHANGE_SIZE_TOTAL_LIMIT`` 显式给出。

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


def _env_limit(name: str) -> int | None:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


#: <undecided: 需要新增文件/总改动规模的生产实测（审查负担与拆批成本）>。
#: 未配置 env 时为 None，对应检查不启用；见 docs/issue-5993/pending-values.md。
NEW_FILE_LIMIT = _env_limit("GRAPE_CHANGE_SIZE_NEW_FILE_LIMIT")
TOTAL_LIMIT = _env_limit("GRAPE_CHANGE_SIZE_TOTAL_LIMIT")


def _fmt_limit(limit: int | None) -> str:
    return "未启用" if limit is None else str(limit)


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
             new_file_limit: int | None = NEW_FILE_LIMIT,
             total_limit: int | None = TOTAL_LIMIT) -> dict:
    rows = parse_numstat(numstat_text)
    new_files = parse_name_status(name_status_text)
    violations: list[dict] = []
    total = 0
    for row in rows:
        total += row["added"] + row["deleted"]
        if (new_file_limit is not None and row["path"] in new_files
                and row["added"] > new_file_limit):
            violations.append({
                "kind": "new-file-too-large",
                "path": row["path"],
                "lines": row["added"],
                "limit": new_file_limit,
                "message": (f"新增文件 {row['path']} 有 {row['added']} 行，"
                            f"超过 {new_file_limit} 行上限"),
            })
    if total_limit is not None and total > total_limit:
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


def _ref_exists(ref: str) -> bool:
    return bool(_git("rev-parse", "--verify", "--quiet", ref).strip())


def _default_base() -> str:
    """解析可审计的默认基线（Issue #5993 QA Required）。

    优先 ``GRAPE_PR_DIFF``，其次 ``GRAPE_WORK_BRANCH`` / CI 的 ``GITHUB_BASE_REF``，
    最后 origin/HEAD。解析不到返回空串——由 ``collect`` 显式报错，禁止静默回退
    ``HEAD~1``（只会审最后一个提交，PR 全量超限被漏掉）。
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


def collect(base: str = "", head: str = "HEAD") -> dict:
    """读取 git diff；缺少可比基线时显式报错（禁止静默 HEAD~1 降级）。"""
    if not base:
        raise RuntimeError("无可比基线（未指定 --base 且无法从 GRAPE_WORK_BRANCH/"
                           "GITHUB_BASE_REF/origin HEAD 解析）")
    rng = f"{base}...{head}"
    numstat = _git("diff", "--numstat", rng)
    status = _git("diff", "--name-status", rng)
    if not numstat and not status:
        raise RuntimeError(f"无法读取 git diff（范围 {rng} 为空或基线不存在）")
    return evaluate(numstat, status)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="改动规模门禁")
    ap.add_argument("--base", default=None,
                    help="比较基线（如 origin/dev）；缺省自动解析，解析不到则显式报错")
    ap.add_argument("--head", default="HEAD")
    ap.add_argument("--new-file-limit", type=int, default=NEW_FILE_LIMIT)
    ap.add_argument("--total-limit", type=int, default=TOTAL_LIMIT)
    ap.add_argument("--warn", action="store_true", help="告警模式：只打印不阻断")
    args = ap.parse_args(argv)

    base = args.base or _default_base()
    try:
        result = collect(base, args.head)
        if (args.new_file_limit != NEW_FILE_LIMIT
                or args.total_limit != TOTAL_LIMIT):
            rng = f"{base}...{args.head}"
            result = evaluate(_git("diff", "--numstat", rng),
                              _git("diff", "--name-status", rng),
                              args.new_file_limit, args.total_limit)
    except Exception as e:  # noqa: BLE001
        print(f"check-change-size: 无法计算 diff：{e}", file=sys.stderr)
        return 0 if args.warn else 1

    violations = result["violations"]
    limits = (f"新增文件≤{_fmt_limit(args.new_file_limit)} 行，"
              f"总改动≤{_fmt_limit(args.total_limit)} 行")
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
