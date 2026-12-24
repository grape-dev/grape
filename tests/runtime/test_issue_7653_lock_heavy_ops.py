"""Issue #7653：`_ensure_issue_worktree_impl` 锁内慢操作外移的回归断言。

验证四件事，缺一条都可能让慢操作悄悄回流锁内、让「放锁」名存实亡，或让锁外
stale 结果在锁内被继续消费：

1. 门禁脚本能抓到「持锁期间执行慢操作」的合成违规（非空转），并跳过
   `with _repo_lock_released(base):` 块体；
2. `_repo_lock_released` 在慢操作期间真正释放仓库锁、退出后重新获取；
3. `_ensure_issue_worktree_impl` 的 `_repo_lock` 块内不含慢操作，且慢操作均位于
   `_repo_lock_released` 块体并从锁外结果复核；
4. 并发 cleanup 在锁外慢操作期间删除工位时，ensure 复核出 stale 并重试，不会用
   stale 结果继续写；复核耗尽后放弃而不是交付失效工位。
"""
from __future__ import annotations

import ast
import importlib.util
import os
import subprocess
import threading
from pathlib import Path

import pytest

from src.domains.runtime.engine import repogit

REPO_ROOT = Path(__file__).resolve().parents[2]
REPOGIT = REPO_ROOT / "src" / "domains" / "runtime" / "engine" / "repogit.py"
GATE = REPO_ROOT / "scripts" / "check_lock_heavy_ops.py"
TEST_REPO = "gitcode:owner/repo"


def _load_gate():
    spec = importlib.util.spec_from_file_location("check_lock_heavy_ops_7653", GATE)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def test_gate_detects_slow_call_inside_repo_lock():
    gate = _load_gate()
    tree = ast.parse(
        "def bad(base):\n"
        "    with _repo_lock(base):\n"
        "        restore_worktree_from_bundle('a', 'b', 'c')\n"
    )
    body = tree.body[0].body[0].body
    assert "restore_worktree_from_bundle" in gate._heavy_labels(body), \
        "门禁未识别 `_repo_lock` 持锁期间的慢操作（慢操作会重新泄回锁内）"


def test_gate_skips_slow_call_inside_released_block():
    gate = _load_gate()
    tree = ast.parse(
        "def ok(base):\n"
        "    with _repo_lock(base):\n"
        "        with _repo_lock_released(base):\n"
        "            restore_worktree_from_bundle('a', 'b', 'c')\n"
        "        precheck_baseline_alignment()\n"
    )
    body = tree.body[0].body[0].body
    assert gate._heavy_labels(body) == ["precheck_baseline_alignment"], \
        "门禁必须跳过 `_repo_lock_released` 块体，同时继续拦截放锁块外的慢操作"


def test_repo_lock_released_drops_then_reacquires():
    base = "/tmp/grape-7653-repo-lock-probe"
    lock = repogit._repo_lock(base)
    lock.acquire()
    acquired: dict[str, bool] = {}

    def _other():
        ok = lock.acquire(timeout=2)
        acquired["ok"] = bool(ok)
        if ok:
            lock.release()

    try:
        with repogit._repo_lock_released(base):
            t = threading.Thread(target=_other)
            t.start()
            t.join(3)
            assert acquired.get("ok") is True, "慢操作期间仓库锁未被真正释放"
        assert lock.acquire(timeout=0.3) is False, "退出后未重新获取仓库锁"
    finally:
        lock.release()


def test_ensure_issue_worktree_slow_ops_outside_repo_lock():
    gate = _load_gate()
    tree = ast.parse(REPOGIT.read_text(encoding="utf-8"))
    fn = next(n for n in tree.body
              if isinstance(n, ast.FunctionDef) and n.name == "_ensure_issue_worktree_impl")

    lock_nodes = []
    for node in ast.walk(fn):
        if isinstance(node, (ast.With, ast.AsyncWith)):
            if any(gate._is_lock_expr(item.context_expr) for item in node.items):
                lock_nodes.append(node)
    assert lock_nodes, "_ensure_issue_worktree_impl 应仍保留 _repo_lock 临界区"
    for node in lock_nodes:
        assert gate._heavy_labels(node.body) == [], \
            f"第 {node.lineno} 行 _repo_lock 块内仍有慢操作"

    slow_names = {
        "precheck_baseline_alignment",
        "restore_worktree_from_bundle",
        "align_diverged_worktree",
        "_self_heal_diverged_branch",
        "_align_author_pr_delivery",
        "_align_inspector_delivery",
        "_refresh_baseline_ref",
        "_validate_issue_baseline",
    }
    module_tree = ast.parse(REPOGIT.read_text(encoding="utf-8"))
    released_calls = set()
    for sub in ast.walk(module_tree):
        if not isinstance(sub, ast.Call):
            continue
        f = sub.func
        name = f.id if isinstance(f, ast.Name) else getattr(f, "attr", "")
        if name != "_repo_lock_released_retry" or len(sub.args) < 2:
            continue
        op = sub.args[1]
        if isinstance(op, ast.Call) and getattr(op.func, "id", "") == "partial" and op.args:
            arg0 = op.args[0]
            if isinstance(arg0, ast.Name):
                released_calls.add(arg0.id)
    assert slow_names <= released_calls, \
        f"慢操作必须经 `_repo_lock_released_retry` 在锁外执行，缺: {sorted(slow_names - released_calls)}"
    retry_fn = next(n for n in module_tree.body
                    if isinstance(n, ast.FunctionDef) and n.name == "_repo_lock_released_retry")
    retry_contexts = [n for n in ast.walk(retry_fn)
                      if isinstance(n, ast.With)
                      and any(gate._is_release_expr(item.context_expr) for item in n.items)]
    assert retry_contexts, "`_repo_lock_released_retry` 必须通过 `_repo_lock_released` 释放锁"


def test_ensure_issue_worktree_calls_revalidate_after_reacquire():
    source = REPOGIT.read_text(encoding="utf-8")
    for predicate in (
            "_precheck_result_valid",
            "_align_result_valid",
            "_self_heal_result_valid",
            "_restore_result_valid",
            "_delivery_result_valid",
            "_baseline_refresh_result_valid",
            "_baseline_validation_valid"):
        assert predicate in source, f"锁外结果缺少复核入口: {predicate}"
    assert "if revalidate(result):" in source, "_repo_lock_released_retry 未消费复核结果"


@pytest.fixture
def git_src(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=src, check=True,
                   capture_output=True, text=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"],
                   cwd=src, check=True, capture_output=True, text=True)
    subprocess.run(["git", "config", "user.name", "Test User"],
                   cwd=src, check=True, capture_output=True, text=True)
    subprocess.run(["git", "config", "receive.denyCurrentBranch", "ignore"],
                   cwd=src, check=True, capture_output=True, text=True)
    (src / "a.txt").write_text("v1", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=src, check=True,
                   capture_output=True, text=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=src, check=True,
                   capture_output=True, text=True)
    return src


@pytest.fixture(autouse=True)
def _patch(git_src, tmp_path, monkeypatch):
    monkeypatch.setattr("src.kernel.config.WORKSPACE_DIR", str(tmp_path / "ws"))
    monkeypatch.setattr(repogit, "clone_url_for", lambda repo_key: str(git_src))
    monkeypatch.delenv("GRAPE_WORKSPACE_STRICT", raising=False)
    monkeypatch.delenv("GRAPE_WORKSPACE_TTL_HOURS", raising=False)
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Test User")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "test@example.com")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "Test User")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "test@example.com")
    yield


def test_concurrent_cleanup_during_lock_released_slow_op_aborts_stale_result(
        monkeypatch):
    wt = repogit.ensure_issue_worktree(TEST_REPO, "coding", "7653", work_branch="main")
    assert wt and os.path.isdir(wt), "预置工位失败"

    started = threading.Event()
    cleaned = threading.Event()
    calls: list[int] = []
    cleanup_result: dict[str, bool] = {}
    orig_precheck = repogit.precheck_baseline_alignment

    def _slow_precheck(*args, **kwargs):
        calls.append(1)
        started.set()
        assert cleaned.wait(5), "cleanup 未在仓库锁释放期间执行"
        return orig_precheck(*args, **kwargs)

    monkeypatch.setattr(repogit, "precheck_baseline_alignment", _slow_precheck)

    def _cleanup():
        assert started.wait(5), "ensure 未进入锁外慢操作"
        cleanup_result["removed"] = repogit.cleanup_issue_worktree(
            TEST_REPO, "coding", "7653", force=True)
        cleaned.set()

    t = threading.Thread(target=_cleanup)
    t.start()
    out = repogit.ensure_issue_worktree(TEST_REPO, "coding", "7653", work_branch="main")
    t.join(5)

    assert cleanup_result.get("removed") is True, "并发 cleanup 应成功删除工位"
    assert len(calls) == repogit._REPO_LOCK_RELEASE_MAX_ATTEMPTS, \
        f"锁外结果失效必须重试到上限，实际调用 {len(calls)} 次"
    assert out is None, "复核持续失效时不得交付被并发清理的工位"
    assert not os.path.isdir(wt), "失败交付后不得残留或重建失效工位"


def test_precheck_and_align_revalidators_reject_stale_state(git_src):
    wt = repogit.ensure_issue_worktree(TEST_REPO, "coding", "7653", work_branch="main")
    assert wt and os.path.isdir(wt)
    base = repogit.repo_base_dir(TEST_REPO)
    head = repogit.worktree_head_sha(wt)
    assert head

    assert repogit._align_result_valid(
        {"ok": True, "head_sha": head}, wt, base, "feat/issue-7653", "main",
        expected_branch="feat/issue-7653") is True
    assert repogit._align_result_valid(
        {"ok": True, "head_sha": "0" * 40}, wt, base, "feat/issue-7653", "main",
        expected_branch="feat/issue-7653") is False, \
        "工位 HEAD 与锁外结果不一致时必须判定 stale"

    st = repogit._branch_vs_baseline(base, "feat/issue-7653", "main", fetch=False)
    assert repogit._precheck_result_valid(
        {"action": "aligned", "ahead": st["ahead"], "behind": st["behind"]},
        base, "feat/issue-7653", "main", work_dir=wt) is True
    assert repogit._precheck_result_valid(
        {"action": "not_needed", "ahead": 7, "behind": 0},
        base, "feat/issue-7653", "main", work_dir=wt) is False, \
        "锁外预检结果与复核后的分支计数不一致时必须判定 stale"
