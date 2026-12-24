#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""PR 增量门禁执行入口（Issue #6882）。

按变更文件映射分批执行（守卫集始终全量，域收敛只作用于业务用例），分域施加
超时/内存预算，产出归因结论（新增失败 / 基线既有失败 / 资源不足）。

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
from dataclasses import dataclass, field

_REPO_ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, _REPO_ROOT)

from src.domains.runtime.engine.incremental_gate import (  # noqa: E402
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


@dataclass
class _RunState:
    """执行态：已执行批、失败用例、资源不足批。

    未执行清单不在登记时刻求值：单域超时后循环继续，其余批照常执行并进入
    已执行——登记时刻的 remaining 快照随后续批执行而失真，会让同一批命令
    同时出现在「已完成」与「未执行」两侧。``to_batches`` 收敛时一次性求值，
    保证两侧互斥。
    """

    commands: list[str]
    executed: list[str] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)
    resource_batches: list[str] = field(default_factory=list)

    def remaining(self) -> list[str]:
        return [c for c in self.commands if c not in self.executed]

    def to_batches(self) -> dict:
        pending = self.remaining()
        return {"executed": list(self.executed),
                "resource_pending": [(b, list(pending)) for b in self.resource_batches]}


def _classify_batch(command: str, rc: int) -> str:
    """make 批（lint / test-js / deploy-preflight）出错退出码恰为 2，与 pytest 批
    rc=2（内部/收集错误）语义不同——按 make 口径归失败，避免把守卫失败掩盖成资源不足。"""
    return classify_exit(rc, batch_kind="make" if command.startswith("make ") else "pytest")


def _record_batch(state: _RunState, command: str, rc: int | None, log: str) -> None:
    """登记单批结论。

    ``rc=None`` 表示单批超时：该批已尝试，先计入已执行，再登记为资源不足批；
    其未执行清单在 ``to_batches`` 收敛时统一求值（见 ``_RunState`` 文档）。
    """
    state.executed.append(command)
    kind = "resource" if rc is None else _classify_batch(command, rc)
    if kind == "resource":
        state.resource_batches.append(command)
    elif rc != 0:
        ids = _parse_test_ids(log)
        # 不可解析的失败批也必须留痕，否则失败被静默吞掉、退出码仍为 0
        state.failures.extend(ids or [f"{command}:rc={rc}"])


def _execute_commands(state: _RunState, *, timeout_domain: int | None,
                      mem_limit_mb: int | None, timeout_total: int | None) -> None:
    started = time.monotonic()
    for command in state.commands:
        if timeout_total is not None and time.monotonic() - started >= timeout_total:
            # 总预算耗尽：该批及其后全部未执行批只登记一次，不逐批重复登记
            state.resource_batches.append(command)
            return
        try:
            rc, log = _run_batch(command, timeout_domain, mem_limit_mb)
        except subprocess.TimeoutExpired:
            _record_batch(state, command, None, "")
            continue
        _record_batch(state, command, rc, log)


def _parse_args(argv: list[str] | None) -> tuple[argparse.ArgumentParser, argparse.Namespace]:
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
    return parser, parser.parse_args(argv)


def _collect_changed(parser: argparse.ArgumentParser, args: argparse.Namespace) -> list[str]:
    if args.files_from:
        with open(args.files_from, encoding="utf-8") as fh:
            changed = [line.strip() for line in fh if line.strip()]
    else:
        if not args.base:
            parser.error("需要 --base 或 --files-from 之一提供变更清单")
        if args.base == args.head:
            # --base HEAD --head HEAD → 空 diff 静默通过（D6② 禁止形态）
            parser.error("--base 与 --head 相同（空 diff）；传 GATE_BASE=origin/<合入分支>")
        changed = collect_changed_files(args.base, args.head)
    if not changed:
        # base 解析到与 head 相同树 / 空 files-from 同为空变更集：只跑守卫集、
        # 无未覆盖标注、退 0，与 D6② 禁止的空 diff 静默通过同形，必须显式失败
        parser.error("变更清单为空（空 diff）；核对 GATE_BASE=origin/<合入分支> 是否指向正确基线")
    return changed


def _write_json(path: str | None, payload: dict) -> None:
    if not path:
        return
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)


def main(argv: list[str] | None = None) -> int:
    parser, args = _parse_args(argv)
    plan = plan_gate(_collect_changed(parser, args),
                     full_business_fallback=args.full_business_fallback)
    commands = build_gate_commands(plan)

    if args.dry_run:
        print(render_conclusion(plan, {}, {}))
        print("\n### 执行命令清单")
        print("\n".join(f"- {cmd}" for cmd in commands))
        _write_json(args.json_out, {"plan": plan.to_dict(), "commands": commands})
        return EXIT_PASS

    state = _RunState(commands)
    _execute_commands(state, timeout_domain=args.timeout_domain,
                      mem_limit_mb=args.mem_limit_mb, timeout_total=args.timeout_total)

    attribution = attribute_failures(state.failures, _load_baseline(args.baseline_failures))
    batches = state.to_batches()
    summary = render_conclusion(plan, attribution, batches)
    print(summary)

    commit_sha = subprocess.run(
        ["git", "rev-parse", "--short", "HEAD"],
        capture_output=True, text=True, cwd=_REPO_ROOT, check=True).stdout.strip()
    result = {
        "plan": plan.to_dict(),
        "commands": commands,
        "executed": state.executed,
        "attribution": attribution,
        "resource_pending": [{"batch": b, "pending": p}
                             for b, p in batches["resource_pending"]],
        "test_evidence": to_test_evidence(
            plan, attribution, batches, commit_sha=commit_sha,
            baseline_confirmed=bool(args.baseline_failures)),
        "summary": summary,
    }
    _write_json(args.json_out, result)
    if attribution["new"]:
        return EXIT_NEW_FAILURE
    if state.resource_batches:
        return EXIT_RESOURCE
    return EXIT_PASS


if __name__ == "__main__":
    raise SystemExit(main())
