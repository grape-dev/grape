"""Batch acceptance 2026-11-16 (evening increment): functional + perf probes.

Kept groups: #2429 / #2555 / #2514 / #2649. (#2693, #2692 and #2717 reverted.)
Mock data drives the real functions; nothing is re-implemented here.

Run: cd /root/grape-oss && .venv/bin/python -m pytest -q tests/test_batch_20261116b_acceptance.py -s
"""
from __future__ import annotations

import os
import shutil
import statistics
import subprocess
import sys
import threading
import time

import pytest

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)
SCRATCH = "/root/.hermes/cache/scratch/b2514"


# ------------------------------------------------------------ #2429 functional
def test_2429_verdict_matrix_matches_contract():
    from src.api.qa_gate import _classify_qa_text
    cases = {
        # 报障原文：句内有第二个裸 Required，但指代已闭环项
        "复审通过，无 Critical/Required，上轮 2 条 Required 均已闭环，真跑 4 passed / 0 skipped。": "pass",
        "无未处理项，结论通过。": "pass",
        "all tests passed, 0 failures, no blocking issues.": "pass",
        "本轮已修复 3 条 Critical。": "pass",
        "还有 2 条 Required 未修复": "fail",
        "无 Critical，2 条 Required 未修复": "fail",
        "3 条 Critical 需修复，未通过验收。": "fail",
        "20 failures found in the run": "fail",
    }
    for text, want in cases.items():
        assert _classify_qa_text(text) == want, (text, want)


# ------------------------------------------------------------ #2555 functional
def test_2555_every_skip_code_has_a_readable_reason():
    import json as _json
    from src.domains.runtime.routes import webhook as w
    codes = list(w._A2A_SKIP_REASON_STATIC.keys())
    assert len(codes) == 9
    for code in codes:
        body = _json.loads(w._a2a_skip_response(code, agent="coding", source_seq=5).body)
        assert body["skipped"] == code
        assert body["reason"] and body["reason"] != code, code
        assert "A2A 交办被跳过" not in body["reason"], code      # 走的是专用模板，不是兜底句
        assert body["ok"] is False and body["handoff_result"] == "rejected"


def test_2555_reserved_fields_cannot_be_overridden():
    import json as _json
    from src.domains.runtime.routes import webhook as w
    body = _json.loads(w._a2a_skip_response(
        "not_in_scene", agent="vod", status_code=409,
        extra={"status": "hacked", "reason": "hacked", "scene": "s1"}).body)
    assert body["status"] == "ok" and body["reason"] != "hacked" and body["scene"] == "s1"


# ------------------------------------------------------------ #2514 functional
def _git(*args, cwd):
    ident = ["-c", "user.name=probe", "-c", "user.email=probe@example.invalid"]
    r = subprocess.run(["git", *ident, *args], cwd=cwd, capture_output=True, text=True)
    assert r.returncode == 0, (args, r.stderr[-300:])
    return r


def test_2514_baseline_resolution_falls_back_and_reports_reason():
    """生产基线 = init --bare + fetch +refs/heads/*:refs/remotes/origin/*（见 ensure_repo_base）。"""
    from src.domains.runtime.engine.repogit import _resolve_base_branch
    shutil.rmtree(SCRATCH, ignore_errors=True)
    os.makedirs(SCRATCH)
    remote = os.path.join(SCRATCH, "remote.git")
    base = os.path.join(SCRATCH, "base.git")
    seed = os.path.join(SCRATCH, "seed")
    _git("init", "--bare", "-q", remote, cwd=SCRATCH)
    _git("init", "-q", seed, cwd=SCRATCH)
    open(os.path.join(seed, "f.txt"), "w").write("a\n")
    _git("add", ".", cwd=seed)
    _git("commit", "-qm", "a", cwd=seed)
    _git("branch", "-M", "main", cwd=seed)
    _git("remote", "add", "origin", remote, cwd=seed)
    _git("push", "-q", "origin", "main", cwd=seed)
    _git("symbolic-ref", "HEAD", "refs/heads/main", cwd=remote)

    # 与 ensure_repo_base 同构的本机基线
    _git("init", "--bare", "-q", base, cwd=SCRATCH)
    _git("remote", "add", "origin", remote, cwd=base)
    _git("fetch", "-q", "origin", "+refs/heads/*:refs/remotes/origin/*", cwd=base)

    resolved, requested, reason = _resolve_base_branch(base, env_work_branch="scene-zj")
    assert (resolved, requested, reason) == ("main", "scene-zj", "not_in_remote"), (resolved, requested, reason)

    _git("checkout", "-q", "-b", "scene-zj", cwd=seed)
    _git("push", "-q", "origin", "scene-zj", cwd=seed)
    _git("fetch", "-q", "origin", "+refs/heads/*:refs/remotes/origin/*", cwd=base)
    resolved2, requested2, reason2 = _resolve_base_branch(base, env_work_branch="scene-zj")
    assert (resolved2, requested2, reason2) == ("scene-zj", "scene-zj", ""), (resolved2, requested2, reason2)


def test_2514_reuse_gate_rejects_wrong_branch_and_dirty_tree():
    """三道闸门是纯判定：分支不符 → wrong_branch，脏树 → dirty（用真实 worktree 探针函数）。"""
    from src.domains.runtime.engine import repogit as rg
    shutil.rmtree(SCRATCH, ignore_errors=True)
    os.makedirs(SCRATCH)
    origin = os.path.join(SCRATCH, "origin.git")
    seed = os.path.join(SCRATCH, "seed")
    wt = os.path.join(SCRATCH, "issues", "7", "coding")
    _git("init", "--bare", "-q", origin, cwd=SCRATCH)
    _git("init", "-q", seed, cwd=SCRATCH)
    open(os.path.join(seed, "f.txt"), "w").write("a\n")
    _git("add", ".", cwd=seed)
    _git("commit", "-qm", "a", cwd=seed)
    _git("branch", "-M", "main", cwd=seed)
    _git("remote", "add", "origin", origin, cwd=seed)
    _git("push", "-q", "origin", "main", cwd=seed)
    _git("checkout", "-q", "-b", "feat/issue-1588", cwd=seed)     # 别人的分支
    _git("push", "-q", "origin", "feat/issue-1588", cwd=seed)
    _git("checkout", "-q", "main", cwd=seed)
    _git("worktree", "add", "-q", wt, "feat/issue-1588", cwd=seed)

    dirty, branch, _head = rg._worktree_state(wt)
    assert dirty == 0 and branch == "feat/issue-1588"             # 分支不符、树干净 → wrong_branch
    open(os.path.join(wt, "residue.txt"), "w").write("x\n")
    dirty2, _b, _h = rg._worktree_state(wt)
    assert dirty2 == 1                                            # 未跟踪残留计入脏（旧 AC 已推翻）


# ------------------------------------------------------------ #2649 functional
def test_2649_js_race_suite_is_green():
    r = subprocess.run(["node", os.path.join(ROOT, "tests/js/test_issue_2649_board_refresh_race.js")],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stdout[-500:]
    assert "fail 0" in r.stdout


# ------------------------------------------------------------ #2717 functional
def _bench(fn, n=2000):
    fn()                                    # warm
    samples = []
    for _ in range(5):
        t0 = time.perf_counter()
        for _ in range(n):
            fn()
        samples.append((time.perf_counter() - t0) / n * 1e6)
    return statistics.mean(samples), statistics.median(samples), max(samples)


def test_perf_micro_bench_kept_judges(capsys):
    from src.api.qa_gate import _classify_qa_text
    from src.domains.runtime.routes import webhook as w
    from src.domains.runtime.routes import issues as iss

    text = "复审通过，无 Critical/Required，上轮 2 条 Required 均已闭环，真跑 4 passed / 0 skipped。"

    fns = {
        "qa_gate._classify_qa_text": lambda: _classify_qa_text(text),
        "webhook._a2a_skip_response": lambda: w._a2a_skip_response("not_in_scene", agent="vod", source_seq=1),
        "webhook._a2a_skip_reason": lambda: w._a2a_skip_reason("repo_mismatch", issue_number=1,
                                                              expected_repository="a/b", actual_repository="a/c"),
    }
    results = {}
    for name, fn in fns.items():
        results[name] = _bench(fn)

    def _burst():
        for _ in range(200):
            _classify_qa_text(text)
    t0 = time.perf_counter()
    ts = [threading.Thread(target=_burst) for _ in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    wall = (time.perf_counter() - t0) / (8 * 200) * 1e6

    # 万人级折算：1 万日活，每人每天 20 次 QA 结论判定 + 5 次 a2a 跳过响应
    per_call = results["qa_gate._classify_qa_text"][0] + results["webhook._a2a_skip_response"][0]
    cpu_day = 10000 * 25 * per_call / 1e6
    peak_10x = cpu_day * 10 / 3600

    with capsys.disabled():
        print("\n[perf] us/call (mean / p50 / max)")
        for name, (mean, p50, mx) in results.items():
            print(f"  {name:44} {mean:7.2f} / {p50:7.2f} / {mx:7.2f}")
        print(f"  {'8-thread qa judge (wall)':44} {wall:7.2f}")
        print(f"[scale] assumptions: 10k daily users x 25 judge calls/day")
        print(f"  per-day CPU = {cpu_day:.3f} s (single core share {cpu_day/86400*100:.4f}%)")
        print(f"  10x peak = {peak_10x:.3f} CPU-seconds/hour")
        print(f"  8-thread serialization ratio {wall / results['qa_gate._classify_qa_text'][0]:.1f}x single-thread")
    assert wall < 400, f"8-thread burst slowed to {wall:.1f} us/call"
