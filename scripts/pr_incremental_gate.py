#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""PR 增量门禁执行入口（Issue #6882）。

按变更文件映射分批执行（守卫集始终全量，域收敛只作用于业务用例），分域施加
超时/内存预算，产出三类归因结论（新增失败 / 基线既有失败 / 资源不足）。

用法：
    python scripts/pr_incremental_gate.py --base origin/dev --head HEAD
    python scripts/pr_incremental_gate.py --files-from changed.txt --dry-run
    python scripts/pr_incremental_gate.py --base origin/dev \
        --baseline-failures baseline.json --json-out result.json

预算（秒 / MB，可用 env 覆盖）：--timeout-total / --timeout-domain /
--mem-limit-mb 对应 GRAPE_GATE_TIMEOUT_TOTAL / GRAPE_GATE_TIMEOUT_DOMAIN /
GRAPE_GATE_MEM_LIMIT_MB。
退出码：0=通过（允许带未覆盖标注）；1=新增失败；3=资源不足。
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time

_REPO_ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, _REPO_ROOT)

from src.domains.runtime.engine.incremental_gate import (  # noqa: E402
    GATE_LINT_COMMAND,
    attribute_failures,
    build_gate_commands,
    classify_exit,
    plan_gate,
    render_conclusion,
    to_test_evidence,
)

EXIT_PASS, EXIT_NEW_FAILURE, EXIT_RESOURCE = 0, 1, 3


def _env_int(name: str) -> int | None:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def collect_changed_files(base: str, head: str) -> list[str]:
    out = subprocess.run(
        ["git", "diff", "--name-only", f"{base}...{head}"],
        capture_output=True, text=True, cwd=_REPO_ROOT, check=True)
    return [line.strip() for line in out.stdout.splitlines() if line.strip()]


def _run_batch(command: str, timeout: int | None, mem_limit_mb: int | None) -> tuple[int, str]:
    if mem_limit_mb:
        command = f"ulimit -v {mem_limit_mb * 1024}; {command}"
    proc = subprocess.run(command, shell=True, cwd=_REPO_ROOT,
                           capture_output=True, text=True, timeout=timeout)
    return proc.returncode, (proc.stdout + proc.stderr)


def _parse_test_ids(log: str) -> list[str]:
    """从 pytest -q 失败输出抽 FAILED/ERROR 用例 id（可追溯清单）。"""
    ids = []
    for line in log.splitlines():
        tokens = line.strip().split()
        if len(tokens) > 1 and tokens[0] in ("FAILED", "ERROR") and "::" in tokens[1]:
            ids.append(tokens[1])
    return ids


def _load_baseline(path: str | None) -> list[str]:
    if not path:
        return []
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    if isinstance(data, dict):
        data = data.get("failures") or list(data.keys())
    return [str(t) for t in data]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="PR incremental gate (Issue #6882)")
    parser.add_argument("--base", default=None, help="基线引用（默认取 --files-from）")
    parser.add_argument("--head", default="HEAD")
    parser.add_argument("--files-from", default=None, help="变更文件清单文件（每行一路径）")
    parser.add_argument("--baseline-failures", default=None, help="基线既有失败 JSON（数组或 {failures: []}）")
    parser.add_argument("--timeout-total", type=int, default=_env_int("GRAPE_GATE_TIMEOUT_TOTAL"))
    parser.add_argument("--timeout-domain", type=int, default=_env_int("GRAPE_GATE_TIMEOUT_DOMAIN"))
    parser.add_argument("--mem-limit-mb", type=int, default=_env_int("GRAPE_GATE_MEM_LIMIT_MB"),
                        help="单域进程地址空间上限（ulimit -v，防 oom-kill 前置预算）")
    parser.add_argument("--full-business-fallback", action="store_true",
                        help="无映射时执行全部业务域（替代安全子集回落）")
    parser.add_argument("--dry-run", action="store_true", help="只输出执行计划与命令清单")
    parser.add_argument("--json-out", default=None, help="结论 JSON 落盘路径")
    args = parser.parse_args(argv)

    if args.files_from:
        with open(args.files_from, encoding="utf-8") as fh:
            changed = [line.strip() for line in fh if line.strip()]
    elif args.base:
        if args.base == args.head:
            # --base HEAD --head HEAD → 空 diff 静默通过（D6② 禁止形态）
            parser.error("--base 与 --head 相同（空 diff）；传 GATE_BASE=origin/<合入分支>")
        changed = collect_changed_files(args.base, args.head)
    else:
        parser.error("需要 --base 或 --files-from 之一提供变更清单")

    plan = plan_gate(changed, full_business_fallback=args.full_business_fallback)
    commands = build_gate_commands(plan)

    if args.dry_run:
        print(render_conclusion(plan, {}, {}))
        print("\n### 执行命令清单")
        print("\n".join(f"- {cmd}" for cmd in commands))
        if args.json_out:
            with open(args.json_out, "w", encoding="utf-8") as fh:
                json.dump({"plan": plan.to_dict(), "commands": commands},
                          fh, ensure_ascii=False, indent=2)
        return EXIT_PASS

    baseline = _load_baseline(args.baseline_failures)
    failures: list[str] = []
    resource_batches: list[tuple[str, list[str]]] = []
    executed: list[str] = []
    started = time.monotonic()

    def _remaining_commands() -> list[str]:
        return [c for c in commands if c not in executed]

    def _out_of_budget() -> bool:
        return args.timeout_total is not None and \
            time.monotonic() - started >= args.timeout_total

    if plan.run_lint:
        rc, log = _run_batch(GATE_LINT_COMMAND, args.timeout_domain, args.mem_limit_mb)
        executed.append(GATE_LINT_COMMAND)
        # make 批按 lint 口径分类：rc=2 是构建/守卫错误（失败），不归资源不足
        if classify_exit(rc, batch_kind="lint") == "resource":
            resource_batches.append((GATE_LINT_COMMAND, _remaining_commands()))
        elif rc != 0:
            failures.extend(_parse_test_ids(log))
            failures.append(f"{GATE_LINT_COMMAND}:rc={rc}")

    for command in (c for c in commands if c not in executed):
        if _out_of_budget():
            # 总预算耗尽只登记一次（pending 清单已含全部未执行批，break 防逐批重复登记）
            resource_batches.append((command, _remaining_commands()))
            break
        try:
            rc, log = _run_batch(command, args.timeout_domain, args.mem_limit_mb)
        except subprocess.TimeoutExpired:
            resource_batches.append((command, _remaining_commands()))
            continue
        executed.append(command)
        kind = classify_exit(rc, batch_kind="pytest")
        if kind == "resource":
            resource_batches.append((command, _remaining_commands()))
        elif rc != 0:
            ids = _parse_test_ids(log)
            if ids:
                failures.extend(ids)
            else:
                # 不可解析的失败批也必须留痕，否则失败被静默吞掉、退出码仍为 0
                failures.append(f"{command}:rc={rc}")

    attribution = attribute_failures(failures, baseline)
    attribution["resource_batches"] = [b for b, _ in resource_batches]
    batches = {"resource_pending": [(b, p) for b, p in resource_batches]}
    summary = render_conclusion(plan, attribution, batches)
    print(summary)
    commit_sha = subprocess.run(
        ["git", "rev-parse", "--short", "HEAD"],
        capture_output=True, text=True, cwd=_REPO_ROOT, check=True).stdout.strip()
    evidence = to_test_evidence(
        plan, attribution, batches,
        commit_sha=commit_sha,
        baseline_confirmed=bool(args.baseline_failures),
    )
    result = {
        "plan": plan.to_dict(),
        "commands": commands,
        "executed": executed,
        "attribution": attribution,
        "resource_pending": [{"batch": b, "pending": p} for b, p in resource_batches],
        "test_evidence": evidence,
        "summary": summary,
    }
    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as fh:
            json.dump(result, fh, ensure_ascii=False, indent=2)
    if attribution["new"]:
        return EXIT_NEW_FAILURE
    if resource_batches:
        return EXIT_RESOURCE
    return EXIT_PASS


if __name__ == "__main__":
    raise SystemExit(main())
