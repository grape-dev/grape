#!/usr/bin/env python3
"""重算并重锚静默 except 基线（`tests/silent_except_baseline.json`）。

为什么需要这个脚本
------------------
`tests/arch/test_silent_except_ratchet.py` 要求「基线 == 实测」，而基线原来是一个
298 键的 JSON 加两个硬编码常量（`DEV_BASELINE_SHA` / `DEV_BASELINE_TOTAL`），只能手改。
手改必然出错，出错也没人发现：

- 锚点 `e44cca1a1a` 在仓库里根本不存在（`git cat-file -e` 报 Not a valid object name），
  所以「基线只许按 dev 实测重算」这句话从来无法复核；
- 该棘轮没接进 CI，651 个提交累计新增 166 条静默 except 无人拦；
- 13 个文件的基线高于实测合计 22 条、6 条 `EXEMPT_FILES` 配额余 8 条也都高于实测，
  合计 30 条配额是后门——同文件今后真新增的静默 except 会先被它们吞掉。

计数口径与豁免表只有一处定义（测试文件本身），本脚本用 importlib 加载它，
避免脚本与门禁两套实现慢慢漂移。

用法
----
    python scripts/regen_silent_except_baseline.py            # 只算并报告，不写文件
    python scripts/regen_silent_except_baseline.py --check    # CI/本地校对：不一致退出 1
    python scripts/regen_silent_except_baseline.py --write    # 回写（只许持平或下降）

`--write` 一旦发现某个文件/子句的条数比基线**多**，会拒绝写入并列明全部增量；
确认要放宽才加 `--allow-increase`，让「放宽」成为一次显式、可 review 的动作。
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
GATE_PATH = REPO_ROOT / "tests" / "arch" / "test_silent_except_ratchet.py"
BASELINE_PATH = REPO_ROOT / "tests" / "silent_except_baseline.json"


def load_gate():
    spec = importlib.util.spec_from_file_location("_silent_except_gate", GATE_PATH)
    if spec is None or spec.loader is None:
        raise SystemExit(f"无法加载门禁模块: {GATE_PATH}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def measure(gate) -> dict:
    """实测：{src/相对路径: {except 行文本: 条数}}，已扣掉豁免。"""
    counts, details, _ = gate._current_counts()
    measured: dict = {}
    for rel, hits in details.items():
        if not hits:
            continue
        hist = gate._clause_histogram(hits)
        measured[f"src/{rel}"] = {clause: hist[clause] for clause in sorted(hist)}
    return measured


def load_baseline_any():
    """读现有基线；v1（整数计数）格式无法逐子句比对，返回 None 表示按实测重建。"""
    raw = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
    data = {k: v for k, v in raw.items() if k != "_anchor"}
    if not data:
        return {}
    if any(isinstance(v, int) for v in data.values()):
        return None
    return data


def current_commit() -> str:
    out = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=str(REPO_ROOT), capture_output=True, text=True
    )
    sha = out.stdout.strip()
    if out.returncode != 0 or not sha:
        raise SystemExit(f"取不到当前提交（锚点必填）: {out.stderr.strip()}")
    return sha


def diff_against(baseline: dict, measured: dict):
    grown, shrunk, new_files, gone_files = [], [], [], []
    for key, base_hist in baseline.items():
        cur_hist = measured.get(key)
        if cur_hist is None:
            gone_files.append((key, sum(base_hist.values())))
            continue
        for clause in sorted(set(base_hist) | set(cur_hist)):
            base_n, cur_n = base_hist.get(clause, 0), cur_hist.get(clause, 0)
            if cur_n > base_n:
                grown.append((key, clause, base_n, cur_n))
            elif cur_n < base_n:
                shrunk.append((key, clause, base_n, cur_n))
    for key, cur_hist in measured.items():
        if key not in baseline:
            new_files.append((key, sum(cur_hist.values())))
    return grown, shrunk, new_files, gone_files


def render(grown, shrunk, new_files, gone_files) -> list:
    lines = []
    if grown:
        lines.append(f"变多 {len(grown)} 处（+{sum(c - b for _, _, b, c in grown)} 条）：")
        lines += [f"  {k}  [{cl}] {b} → {c}" for k, cl, b, c in grown]
    if new_files:
        lines.append(f"基线里没有的新文件 {len(new_files)} 个（{sum(n for _, n in new_files)} 条）：")
        lines += [f"  {k}  {n} 条" for k, n in new_files]
    if shrunk:
        lines.append(f"变少 {len(shrunk)} 处（-{sum(b - c for _, _, b, c in shrunk)} 条）：")
        lines += [f"  {k}  [{cl}] {b} → {c}" for k, cl, b, c in shrunk]
    if gone_files:
        lines.append(f"基线里已不存在的文件 {len(gone_files)} 个：")
        lines += [f"  {k}  {n} 条" for k, n in gone_files]
    if not lines:
        lines.append("基线与实测完全一致。")
    return lines


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="重算并重锚静默 except 基线")
    parser.add_argument("--write", action="store_true", help="回写基线文件")
    parser.add_argument("--check", action="store_true", help="不一致时退出码 1")
    parser.add_argument(
        "--allow-increase",
        action="store_true",
        help="允许把基线放宽（仅在明确接受新增静默 except 时使用）",
    )
    parser.add_argument("--sha", default="", help="锚点提交，默认当前 HEAD")
    args = parser.parse_args(argv)

    gate = load_gate()
    measured = measure(gate)
    baseline = load_baseline_any()
    if baseline is None:
        print("现有基线还是 v1 整数格式（没有按 except 子句分项），直接以实测重建，不做逐项比对。")
        baseline = {}

    grown, shrunk, new_files, gone_files = diff_against(baseline, measured)
    total = sum(sum(h.values()) for h in measured.values())

    print(f"实测合计: {total} 条 / {len(measured)} 个文件")
    print(f"现有基线: {sum(sum(h.values()) for h in baseline.values())} 条 / {len(baseline)} 个文件")
    for line in render(grown, shrunk, new_files, gone_files):
        print(line)

    increases = bool(grown or new_files)
    clean = not (increases or shrunk or gone_files)

    if not args.write:
        if args.check and not clean:
            print("\n基线需要重算：跑 `python scripts/regen_silent_except_baseline.py --write`。")
            return 1
        return 0

    if increases and not args.allow_increase:
        print(
            "\n拒绝写入：基线只许持平或下降。上面「变多 / 新文件」是真实的静默 except 增长，"
            "要么把它们改成带日志的显式处理，要么确认接受后重跑并加 --allow-increase。"
        )
        return 1

    anchor = {
        "commit": args.sha or current_commit(),
        "total": total,
    }
    payload = {gate.ANCHOR_KEY: anchor}
    payload.update({key: measured[key] for key in sorted(measured)})
    BASELINE_PATH.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=False) + "\n",
        encoding="utf-8",
    )
    print(f"\n已写入 {BASELINE_PATH.relative_to(REPO_ROOT)}（锚点 {anchor['commit'][:10]}，合计 {total}）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
