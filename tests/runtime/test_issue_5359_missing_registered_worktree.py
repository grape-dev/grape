# -*- coding: utf-8 -*-
"""Issue #5359 回归：已登记但目录缺失的 worktree 自愈（仓库锁内 unlock → prune → 重放一次）。

生产形态：工作树目录已被清理，但 base 仓的 `git worktree` 登记仍在（未 locked）。
`git worktree add` 报 ``fatal: '<path>' is a missing but already registered worktree;
use 'add -f' to override, or 'prune'``，部署版本未在失败分支兜底 prune → 建树任务直接
failed，阻塞 qa/coding 链路。

本用例覆盖 Spec 验收项：
1. 手工删除目录但保留登记 → prune 后重放成功；
2. locked 登记 → unlock + prune 后重放成功；
3. 真实冲突只重放一次、不循环，并保留原始错误 / 拒绝降级；
4. 并发建树在仓库锁内串行。

夹具为真实本地 git（bare mirror + 本地源仓），零网络。
"""
import logging
import os
import shutil
import subprocess
import threading
import time

import pytest

from src.domains.runtime.engine import repogit

REPO = "gitcode:owner/repo"


def _git(args, cwd):
    return subprocess.run(["git", "-C", cwd] + args, capture_output=True, text=True)


class _Result:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


@pytest.fixture
def git_src(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    _git(["init", "-b", "main"], str(src))
    _git(["config", "user.email", "test@example.com"], str(src))
    _git(["config", "user.name", "Test User"], str(src))
    (src / "a.txt").write_text("v1", encoding="utf-8")
    _git(["add", "-A"], str(src))
    _git(["commit", "-m", "init"], str(src))
    return src


@pytest.fixture(autouse=True)
def _patch(git_src, tmp_path, monkeypatch):
    monkeypatch.setattr("src.kernel.config.WORKSPACE_DIR", str(tmp_path / "ws"))
    monkeypatch.setattr(repogit, "clone_url_for", lambda repo_key: str(git_src))
    monkeypatch.delenv("GRAPE_WORKSPACE_STRICT", raising=False)
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Test User")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "test@example.com")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "Test User")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "test@example.com")
    yield


@pytest.fixture(autouse=True)
def _clean_state():
    repogit.clear_worktree_failure()
    yield
    repogit.clear_worktree_failure()


def _wt(num, agent="coding", **kw):
    wt = repogit.ensure_issue_worktree(REPO, agent, num, **kw)
    assert wt, f"ensure_issue_worktree({agent}, {num}) 应成功建树"
    return wt


def _has_git(wt):
    p = os.path.join(wt, ".git")
    return os.path.isdir(p) or os.path.isfile(p)


def _registered_paths():
    base = repogit.repo_base_dir(REPO)
    r = _git(["worktree", "list", "--porcelain"], base)
    return [line[len("worktree "):].strip() for line in r.stdout.splitlines()
            if line.startswith("worktree ")]


def _count_registration(wt):
    return len([p for p in _registered_paths()
                if os.path.realpath(p) == os.path.realpath(wt)])


# ===================== 匹配层 =====================

class TestMatcher:
    def test_matches_missing_registered_only(self):
        assert repogit._is_missing_registered_worktree(
            "fatal: '/ws/foo' is a missing but already registered worktree; "
            "use 'add -f' to override, or 'prune'")
        assert not repogit._is_missing_registered_worktree(
            "fatal: '/ws/foo' is a missing but locked worktree")
        assert not repogit._is_missing_registered_worktree(
            "fatal: '/ws/foo' already exists")
        assert not repogit._is_missing_registered_worktree("")


# ===================== ① 手工删目录保留登记 → 自愈成功 =====================

class TestMissingRegisteredSelfHeal:
    def test_manual_delete_self_heals_via_add_failure_branch(self, monkeypatch, caplog):
        """模拟部署版本 preflight 未 prune：add 命中原文后由失败分支自愈。"""
        caplog.set_level(logging.INFO, logger="devops-bot")
        wt = _wt("5359")
        shutil.rmtree(wt)
        # 生产形态：分支 ref 不在，add 走 `-b`（无 --force）才会命中 missing-registered
        _git(["update-ref", "-d", "refs/heads/feat/issue-5359"],
             repogit.repo_base_dir(REPO))
        assert not os.path.exists(wt)
        assert _count_registration(wt) == 1, "前置条件：目录缺失但登记仍在"

        real_prune = repogit._prune_worktree_registrations
        calls = {"n": 0}

        def _skip_preflight(base, token=""):
            calls["n"] += 1
            # 跳过 add 前那次 prune，复现生产「失败分支未兜底」的形态
            if calls["n"] == 1:
                return 0
            return real_prune(base, token=token)

        monkeypatch.setattr(repogit, "_prune_worktree_registrations", _skip_preflight)
        got = _wt("5359", task_id="t-5359")
        assert got == wt
        assert _has_git(wt), "unlock/prune 后重放 add 必须重建出带 .git 的 worktree"
        assert _count_registration(wt) == 1, "失效登记应被 prune 回收后只剩一条"
        assert "workspace.worktree_missing_registered_replay" in caplog.text
        assert "workspace.worktree_missing_registered_recovered" in caplog.text
        assert "retried=1" in caplog.text

    def test_recovered_worktree_is_writable(self, monkeypatch):
        wt = _wt("5359a")
        shutil.rmtree(wt)
        _git(["update-ref", "-d", "refs/heads/feat/issue-5359a"],
             repogit.repo_base_dir(REPO))
        real_prune = repogit._prune_worktree_registrations
        calls = {"n": 0}

        def _skip_preflight(base, token=""):
            calls["n"] += 1
            if calls["n"] == 1:
                return 0
            return real_prune(base, token=token)

        monkeypatch.setattr(repogit, "_prune_worktree_registrations", _skip_preflight)
        got = _wt("5359a")
        assert got == wt and _has_git(wt)
        with open(os.path.join(wt, "after-fix.txt"), "w", encoding="utf-8") as f:
            f.write("ok\n")
        _git(["config", "user.email", "agent@example.com"], wt)
        _git(["config", "user.name", "Agent"], wt)
        assert _git(["add", "after-fix.txt"], wt).returncode == 0
        assert _git(["commit", "-m", "verify writable"], wt).returncode == 0


# ===================== ② locked 登记 → unlock + prune → 重放成功 =====================

class TestLockedRegistration:
    def test_locked_missing_unlocks_prunes_and_replays(self, caplog):
        caplog.set_level(logging.INFO, logger="devops-bot")
        wt = _wt("5359b")
        base = repogit.repo_base_dir(REPO)
        assert _git(["worktree", "lock", "--reason", "manual", wt], base).returncode == 0
        shutil.rmtree(wt)
        assert _count_registration(wt) == 1

        with repogit._repo_lock(base):
            res = repogit._recover_missing_registered_worktree(
                REPO, wt, base, "feat/issue-5359b", "main", True)
        assert res["ok"] is True, res
        assert res["unlocked"] is True and res["pruned"] >= 1, res
        assert _has_git(wt)
        assert _count_registration(wt) == 1
        assert "workspace.worktree_missing_registered_recovered" in caplog.text


# ===================== ③ 真实冲突只重放一次、不循环、不降级 =====================

class TestTrueConflictRetriesOnce:
    def test_conflict_retries_exactly_once(self, monkeypatch, caplog):
        caplog.set_level(logging.INFO, logger="devops-bot")
        real_run = repogit._run_git
        calls = {"add": 0}

        def _fake_run(args, **kw):
            if "worktree" in args and "add" in args:
                calls["add"] += 1
                return _Result(
                    returncode=128, stderr=(
                        "fatal: '/ws/x' is a missing but already registered worktree; "
                        "use 'add -f' to override, or 'prune'"))
            return real_run(args, **kw)

        monkeypatch.setattr(repogit, "_run_git", _fake_run)
        assert repogit.ensure_issue_worktree(
            REPO, "coding", "5359c", task_id="t-conflict") is None
        assert calls["add"] == 2, f"首次 add + 仅一次重放，不得循环: {calls['add']}"
        refused = repogit.degrade_refused(REPO, issue_num="5359c", agent_type="coding")
        assert refused.get("code") == repogit.WORKSPACE_WORKTREE_CONFLICT
        assert "workspace.worktree_missing_registered_failed" in caplog.text
        assert "missing-registered self-heal failed" in caplog.text

    def test_conflict_keeps_original_error_text(self, monkeypatch):
        real_run = repogit._run_git

        def _fake_run(args, **kw):
            if "worktree" in args and "add" in args:
                return _Result(
                    returncode=128, stderr=(
                        "fatal: '/ws/x' is a missing but already registered worktree; "
                        "use 'add -f' to override, or 'prune'"))
            return real_run(args, **kw)

        monkeypatch.setattr(repogit, "_run_git", _fake_run)
        assert repogit.ensure_issue_worktree(REPO, "coding", "5359d") is None
        fail = repogit.worktree_last_failure(
            REPO, issue_num="5359d", agent_type="coding")
        assert "missing but already registered worktree" in str(fail), fail


# ===================== ④ 并发建树在仓库锁内串行 =====================

class TestConcurrentBuildsSerialized:
    def test_parallel_adds_are_serialized_by_repo_lock(self, monkeypatch):
        _wt("5359e0")  # 预热 base，避免并发 clone
        real_run = repogit._run_git
        state = {"active": 0, "max": 0}
        guard = threading.Lock()

        def _fake_run(args, **kw):
            if "worktree" in args and "add" in args:
                with guard:
                    state["active"] += 1
                    state["max"] = max(state["max"], state["active"])
                time.sleep(0.15)
                try:
                    return real_run(args, **kw)
                finally:
                    with guard:
                        state["active"] -= 1
            return real_run(args, **kw)

        monkeypatch.setattr(repogit, "_run_git", _fake_run)
        results = {}

        def _build(num):
            results[num] = repogit.ensure_issue_worktree(REPO, "coding", num)

        t1 = threading.Thread(target=_build, args=("5359e1",))
        t2 = threading.Thread(target=_build, args=("5359e2",))
        t1.start()
        t2.start()
        t1.join(timeout=30)
        t2.join(timeout=30)
        assert results.get("5359e1"), "并发任务 e1 应建树成功"
        assert results.get("5359e2"), "并发任务 e2 应建树成功"
        assert state["max"] == 1, f"worktree add 必须在仓库锁内串行: max={state['max']}"