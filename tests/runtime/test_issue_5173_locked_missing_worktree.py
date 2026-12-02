# -*- coding: utf-8 -*-
"""Issue #5173 回归：缺失但 locked 的 worktree 登记自愈（unlock → prune → 重放）。

生产形态：目标目录已被删除，但 base 仓的 worktree 登记仍存在且 `locked`。
`git worktree prune` 按 git 语义**不回收 locked 登记**，`git worktree add` 直接报
`fatal: '<path>' is a missing but locked worktree`，任务在建树第一步 exit -1。

本用例覆盖 Spec 验收项：
1. `classify_worktree_target` 对「目录缺失 + 登记 locked」输出 `locked_missing`；
2. `ensure_issue_worktree` 自动 unlock → prune → 重放 add 建树成功，并输出
   `workspace.worktree_target_locked_cleaned decision=locked_missing ...` 结构化日志；
3. 无法解锁（只读 gitdir 等）时判 failed + 专用错误码 `WORKSPACE_WORKTREE_LOCKED`；
4. `_is_already_exists_collision` 合并覆盖 `already exists` 与 `missing but locked`；
5. 直接重放（`_recover_worktree_already_exists`）对 locked 登记也幂等成功。

夹具为真实本地 git（bare mirror + 本地源仓），零网络。
"""
import logging
import os
import shutil
import subprocess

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


def _lock_and_delete(wt, reason="manual lock"):
    base = repogit.repo_base_dir(REPO)
    r = _git(["worktree", "lock", "--reason", reason, wt], base)
    assert r.returncode == 0, f"worktree lock 失败: {r.stderr}"
    # 目录缺失（登记仍存在且 locked）——生产事故形态
    shutil.rmtree(wt)
    assert not os.path.exists(wt)
    assert any(os.path.realpath(p) == os.path.realpath(wt)
               for p in _registered_paths()), "前置条件：目标仍被登记"


# ===================== 分类层 =====================

class TestClassifyLockedMissing:
    def test_missing_but_locked_is_locked_missing(self):
        wt = _wt("5173")
        _lock_and_delete(wt, reason="manual reason")
        cls = repogit.classify_worktree_target(REPO, repogit.repo_base_dir(REPO), wt)
        assert cls["decision"] == "locked_missing", cls
        assert cls["registered"] is True
        assert "manual reason" in cls["lock_reason"]

    def test_missing_unregistered_is_absent(self):
        _wt("5173a")  # 先建出 base，让 repo_base_dir 存在
        wt = repogit.issue_dir_for(REPO, "coding", "5173b")
        os.makedirs(os.path.dirname(wt), exist_ok=True)
        cls = repogit.classify_worktree_target(REPO, repogit.repo_base_dir(REPO), wt)
        assert cls["decision"] == "absent", cls


# ===================== 处置层：自愈 → 建树成功 =====================

class TestLockedMissingSelfHeal:
    def test_ensure_unlocks_prunes_and_rebuilds(self, caplog):
        caplog.set_level(logging.INFO, logger="devops-bot")
        wt = _wt("5174")
        _lock_and_delete(wt)
        got = _wt("5174", task_id="t-heal")
        assert got == wt
        assert _has_git(wt), "unlock → prune → 重放 add 后必须重建出带 .git 的 worktree"
        assert "workspace.worktree_target_locked_cleaned" in caplog.text
        assert "decision=locked_missing" in caplog.text
        hits = [p for p in _registered_paths() if os.path.realpath(p) == os.path.realpath(wt)]
        assert len(hits) == 1, f"locked 失效登记必须被回收后只剩一条: {hits}"
        # 可写（不是只读会话）
        with open(os.path.join(wt, "after-fix.txt"), "w", encoding="utf-8") as f:
            f.write("ok\n")
        _git(["config", "user.email", "agent@example.com"], wt)
        _git(["config", "user.name", "Agent"], wt)
        assert _git(["add", "after-fix.txt"], wt).returncode == 0
        assert _git(["commit", "-m", "verify writable"], wt).returncode == 0

    def test_second_run_is_idempotent(self):
        wt = _wt("5174a")
        _lock_and_delete(wt)
        assert _wt("5174a") == wt
        # 再跑一次应命中合法 worktree 复用，不报错、不重复登记
        assert _wt("5174a") == wt
        hits = [p for p in _registered_paths() if os.path.realpath(p) == os.path.realpath(wt)]
        assert len(hits) == 1

    def test_direct_replay_unlocks_locked_registration(self):
        wt = _wt("5176")
        _lock_and_delete(wt)
        ok = repogit._recover_worktree_already_exists(
            REPO, wt, repogit.repo_base_dir(REPO), "feat/issue-5176", "main", True)
        assert ok, "重放分支对 locked 登记必须先 unlock 再 prune"
        assert _has_git(wt)


# ===================== 失败层：专用错误码 =====================

class TestLockedFailureCode:
    def test_unlock_failure_uses_locked_code(self, monkeypatch, caplog):
        caplog.set_level(logging.INFO, logger="devops-bot")
        wt = _wt("5175")
        _lock_and_delete(wt)
        real_run = repogit._run_git

        def _fake_run(args, **kw):
            if "worktree" in args and "unlock" in args:
                return _Result(returncode=128,
                               stderr="fatal: could not unlock: Read-only file system")
            return real_run(args, **kw)

        monkeypatch.setattr(repogit, "_run_git", _fake_run)
        assert repogit.ensure_issue_worktree(REPO, "coding", "5175") is None
        refused = repogit.degrade_refused(REPO, issue_num="5175", agent_type="coding")
        assert refused.get("code") == repogit.WORKSPACE_WORKTREE_LOCKED
        assert f"error_code={repogit.WORKSPACE_WORKTREE_LOCKED}" in caplog.text
        assert "git worktree unlock" in caplog.text


# ===================== 重放匹配层 =====================

class TestReplayMatcher:
    def test_matches_both_git_messages(self):
        assert repogit._is_already_exists_collision(
            "fatal: '/ws/foo' already exists")
        assert repogit._is_already_exists_collision(
            "fatal: '/ws/foo' is a missing but locked worktree")
        assert repogit._is_already_exists_collision("") is False