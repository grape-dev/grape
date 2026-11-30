# -*- coding: utf-8 -*-
"""Issue #4972：coding 预置/复用 worktree 的 gitdir 只读 + push lease 基线不一致。

覆盖：
- `.git` 为目录（独立克隆/预置形态）时也能迁移到会话可写 gitdir，工作区文件不动；
- `.git` 目录位于不可改名只读挂载时降级为明确只读提示（含迁移/克隆/显式 lease 路径）；
- 本地 remote-tracking ref 与真实远端不一致时按真实远端对齐（避免 stale info）；
- 远端不可达无法对齐时错误信息指引显式 `--force-with-lease=refs/heads/<branch>:<sha>`。
"""
import errno
import os
import subprocess

import pytest

from src.domains.runtime.engine import branch_guard, repogit


def _git(args, cwd):
    return subprocess.run(["git", "-C", str(cwd)] + args, capture_output=True, text=True)


def _init_repo(path, branch="main"):
    os.makedirs(str(path), exist_ok=True)
    _git(["init", "-b", branch], str(path))
    _git(["config", "user.email", "test@example.com"], str(path))
    _git(["config", "user.name", "Test User"], str(path))
    with open(os.path.join(str(path), "a.txt"), "w", encoding="utf-8") as f:
        f.write("v1")
    _git(["add", "-A"], str(path))
    _git(["commit", "-m", "init"], str(path))
    return str(path)


def _make_standalone_worktree(tmp_path):
    """独立克隆：`.git` 是目录（非指针文件），模拟预置 worktree 形态。"""
    src = _init_repo(tmp_path / "src")
    wt = str(tmp_path / "wt")
    _git(["clone", src, wt], str(tmp_path))
    return src, wt


def _mock_probe_readonly(monkeypatch, readonly_gitdir):
    real = repogit.probe_git_write
    target = os.path.abspath(str(readonly_gitdir))

    def _fake(gitdir):
        if os.path.abspath(str(gitdir)) == target:
            return False, "EROFS: Read-only file system"
        return real(gitdir)

    monkeypatch.setattr(repogit, "probe_git_write", _fake)


class TestGitDirDirectoryRelocation:
    def test_directory_gitdir_relocates_and_keeps_workspace(
            self, tmp_path, monkeypatch):
        src, wt = _make_standalone_worktree(tmp_path)
        monkeypatch.setattr(repogit, "clone_url_for", lambda repo_key: src)
        # 迁移前存在未提交改动：迁移不得丢工作区内容
        with open(os.path.join(wt, "local-change.txt"), "w", encoding="utf-8") as f:
            f.write("keep-me")
        _mock_probe_readonly(monkeypatch, os.path.join(wt, ".git"))

        status = repogit.ensure_worktree_git_writable("gitcode:owner/repo", wt)

        assert status["writable"] is True, status
        assert status["mode"] == "relocated"
        session = status["gitdir"]
        assert session == os.path.join(wt, repogit._SESSION_GITDIR_NAME)
        # .git 由目录切换为指向会话 gitdir 的指针文件
        assert os.path.isfile(os.path.join(wt, ".git"))
        with open(os.path.join(wt, ".git"), encoding="utf-8") as f:
            assert session in f.read()
        # 原 .git 目录留存在工作区内（不删除）
        originals = [n for n in os.listdir(wt)
                     if n.startswith(repogit._SESSION_GITDIR_NAME + "-original-")]
        assert originals, "只读 .git 目录必须改名留存，不得删除"
        assert os.path.isfile(os.path.join(wt, "local-change.txt"))
        # objects 通过 alternates 共享原对象库
        with open(os.path.join(session, "objects", "info", "alternates"),
                  encoding="utf-8") as f:
            assert "objects" in f.read()

        with open(os.path.join(wt, "b.txt"), "w", encoding="utf-8") as f:
            f.write("new")
        assert _git(["add", "b.txt"], wt).returncode == 0
        r = _git(["commit", "-m", "dir shape relocate"], wt)
        assert r.returncode == 0, r.stderr

    def test_unrenamable_readonly_gitdir_degrades_with_hint(
            self, tmp_path, monkeypatch):
        src, wt = _make_standalone_worktree(tmp_path)
        monkeypatch.setattr(repogit, "clone_url_for", lambda repo_key: src)
        _mock_probe_readonly(monkeypatch, os.path.join(wt, ".git"))
        real_rename = os.rename
        dot = os.path.abspath(os.path.join(wt, ".git"))

        def _fake_rename(src_path, dst_path):
            if os.path.abspath(str(src_path)) == dot:
                raise OSError(errno.EROFS, "Read-only file system")
            return real_rename(src_path, dst_path)

        monkeypatch.setattr(os, "rename", _fake_rename)

        status = repogit.ensure_worktree_git_writable("gitcode:owner/repo", wt)

        assert status["writable"] is False
        assert status["mode"] == "readonly"
        assert "read-only mount" in status["reason"]
        assert "ensure_worktree_git_writable" in status["hint"]
        assert "--force-with-lease=refs/heads/" in status["hint"]
        # 未迁移成功：工作区原文件仍在
        assert os.path.isfile(os.path.join(wt, "a.txt"))


class TestPushLeaseBaseline:
    def _remote_with_branch(self, tmp_path, tmp_path_factory=None):
        remote = _init_repo(tmp_path / "remote")
        _git(["checkout", "-b", "feat/issue-4972"], remote)
        with open(os.path.join(remote, "a.txt"), "w", encoding="utf-8") as f:
            f.write("remote-v2")
        _git(["commit", "-am", "remote advance"], remote)
        remote_head = _git(["rev-parse", "HEAD"], remote).stdout.strip()
        return remote, remote_head

    def test_reconciles_stale_remote_tracking_ref(self, tmp_path, monkeypatch):
        remote, remote_head = self._remote_with_branch(tmp_path)
        wt = _init_repo(tmp_path / "wt")
        _git(["remote", "add", "origin", remote], wt)
        _git(["checkout", "-b", "feat/issue-4972"], wt)
        _git(["update-ref", "refs/remotes/origin/feat/issue-4972",
              _git(["rev-parse", "HEAD"], wt).stdout.strip()], wt)
        monkeypatch.setattr(repogit, "clone_url_for", lambda repo_key: remote)

        out = branch_guard.reconcile_remote_tracking_ref(
            "gitcode:owner/repo", "feat/issue-4972", wt)

        assert out["applicable"] is True, out
        assert out["aligned"] is True, out
        assert out["changed"] is True
        now = _git(["rev-parse", "refs/remotes/origin/feat/issue-4972"],
                   wt).stdout.strip()
        assert now == remote_head

    def test_unreachable_remote_gives_explicit_lease_hint(self, tmp_path, monkeypatch):
        remote, remote_head = self._remote_with_branch(tmp_path)
        wt = _init_repo(tmp_path / "wt")
        _git(["remote", "add", "origin", remote], wt)
        _git(["checkout", "-b", "feat/issue-4972"], wt)
        _git(["update-ref", "refs/remotes/origin/feat/issue-4972",
              _git(["rev-parse", "HEAD"], wt).stdout.strip()], wt)
        # 远端查询失败（指向不存在的路径）
        monkeypatch.setattr(repogit, "clone_url_for",
                            lambda repo_key: str(tmp_path / "missing"))

        out = branch_guard.reconcile_remote_tracking_ref(
            "gitcode:owner/repo", "feat/issue-4972", wt)

        assert out["applicable"] is True, out
        assert out["aligned"] is False
        assert "stale info" not in out["hint"]
        assert "--force-with-lease=refs/heads/feat/issue-4972:<remote-sha>" in out["hint"]

    def test_no_origin_is_not_applicable(self, tmp_path):
        wt = _init_repo(tmp_path / "wt")
        out = branch_guard.reconcile_remote_tracking_ref(
            "gitcode:owner/repo", "main", wt)
        assert out["applicable"] is False
        assert out["reason"] == "no_origin"

    def test_explicit_lease_hint_format(self):
        hint = branch_guard.explicit_lease_hint("feat/issue-4972", "abc123")
        assert hint == ("Retry with an explicit lease baseline: "
                        "git push --force-with-lease=refs/heads/feat/issue-4972:abc123 "
                        "origin HEAD")

class TestReadOnlySessionPrompt:
    def test_readonly_prompt_uses_degradation_path(self, tmp_path, monkeypatch):
        from src.domains.runtime.engine import worktree_guard

        wt = str(tmp_path / "wt")
        os.makedirs(wt)
        monkeypatch.setattr(repogit, "repo_binding_status",
                            lambda repo_key, workdir: {"ok": True})
        hint = worktree_guard.readonly_gitdir_degradation_hint(
            os.path.join(wt, ".git"), "worktree is read-only", "feat/issue-4972")
        monkeypatch.setattr(
            repogit, "ensure_worktree_git_writable",
            lambda repo_key, workdir, token="": {
                "writable": False, "mode": "readonly",
                "gitdir": os.path.join(wt, ".git"), "common_dir": "",
                "reason": "worktree is read-only", "hint": hint})

        task = {"repo_key": "gitcode:owner/repo", "agent_type": "coding",
                "issue_id": "4972", "worktree_dir": wt}
        env = {}
        prompt, status = repogit.inject_git_write_context(
            task, env, "base prompt", token="repo-token")

        assert status["mode"] == "readonly"
        assert env["GRAPE_GIT_READONLY"] == "true"
        # 只读分支必须给出可执行降级路径（迁移 → 受控目录克隆 → 显式 lease）
        assert "controlled writable directory" in prompt
        assert "--force-with-lease=refs/heads/feat/issue-4972" in prompt
        # 不得再出现与新降级路径冲突的旧措辞
        assert "do NOT retry git writes" not in prompt
        assert "re-clone the repository into another directory" not in prompt
        assert "Deliver a read-only conclusion" not in prompt

    def test_missing_mode_still_fail_closed(self, tmp_path, monkeypatch):
        wt = str(tmp_path / "wt")
        os.makedirs(wt)
        monkeypatch.setattr(repogit, "repo_binding_status",
                            lambda repo_key, workdir: {"ok": True})
        monkeypatch.setattr(
            repogit, "ensure_worktree_git_writable",
            lambda repo_key, workdir, token="": {
                "writable": False, "mode": "missing", "gitdir": "",
                "reason": "git dir not found", "hint": ""})

        task = {"repo_key": "gitcode:owner/repo", "agent_type": "coding",
                "issue_id": "4972", "worktree_dir": wt}
        env = {}
        prompt, status = repogit.inject_git_write_context(task, env, "base prompt")

        assert status["mode"] == "missing"
        assert env.get("GRAPE_GIT_WORKSPACE_MISSING") == "true"
        assert "GRAPE_GIT_READONLY" not in env
        assert "MISSING" in prompt
        assert "Do NOT deliver a read-only conclusion" in prompt


class TestSessionTokenChannel:
    def test_inject_forwards_token_to_ensure_and_lease(self, tmp_path, monkeypatch):
        wt = _init_repo(tmp_path / "wt")
        monkeypatch.setattr(repogit, "repo_binding_status",
                            lambda repo_key, workdir: {"ok": True})
        seen = {}

        def _fake_ensure(repo_key, workdir, token=""):
            seen["ensure"] = token
            return {"writable": True, "mode": "native",
                    "gitdir": os.path.join(wt, ".git"), "common_dir": "",
                    "reason": "", "hint": ""}

        def _fake_reconcile(repo_key, branch, workdir, token=""):
            seen["lease"] = token
            seen["branch"] = branch
            return {"applicable": True, "aligned": True, "reason": "already_aligned"}

        monkeypatch.setattr(repogit, "ensure_worktree_git_writable", _fake_ensure)
        monkeypatch.setattr(branch_guard, "reconcile_remote_tracking_ref",
                            _fake_reconcile)

        task = {"repo_key": "gitcode:owner/repo", "agent_type": "coding",
                "issue_id": "4972", "worktree_dir": wt}
        env = {}
        repogit.inject_git_write_context(task, env, "base prompt", token="repo-token")

        assert seen["ensure"] == "repo-token"
        assert seen["lease"] == "repo-token"
        assert seen["branch"] == "main"

    def test_placeholder_lease_hint_has_sha_lookup_command(self):
        hint = branch_guard.explicit_lease_hint("feat/issue-4972")
        assert "--force-with-lease=refs/heads/feat/issue-4972:<remote-sha>" in hint
        assert "grape git ls-remote origin refs/heads/feat/issue-4972" in hint


class TestRelocateFailureRecovery:
    def _fail_clone(self, monkeypatch, real_run_git, fail_reset=False):
        class _Result:
            returncode = 1
            stderr = "clone boom"
            stdout = ""

        def _fake(args, *a, **kw):
            if args and args[0] == "clone":
                return _Result()
            if fail_reset and len(args) > 4 and args[2:4] == ["reset", "--mixed"]:
                return _Result()
            return real_run_git(args, *a, **kw)

        monkeypatch.setattr(repogit, "_run_git", _fake)

    def test_restore_failure_marks_missing_not_readonly(self, tmp_path, monkeypatch):
        src, wt = _make_standalone_worktree(tmp_path)
        monkeypatch.setattr(repogit, "clone_url_for", lambda repo_key: src)
        _mock_probe_readonly(monkeypatch, os.path.join(wt, ".git"))
        real_run_git = repogit._run_git
        self._fail_clone(monkeypatch, real_run_git)
        real_rename = os.rename
        dot = os.path.abspath(os.path.join(wt, ".git"))
        backup_prefix = os.path.join(wt, repogit._SESSION_GITDIR_NAME + "-original-")

        def _fake_rename(src_path, dst_path):
            if (str(src_path).startswith(backup_prefix)
                    and os.path.abspath(str(dst_path)) == dot):
                raise OSError(errno.EACCES, "Permission denied")
            return real_rename(src_path, dst_path)

        monkeypatch.setattr(os, "rename", _fake_rename)

        status = repogit.ensure_worktree_git_writable("gitcode:owner/repo", wt)

        assert status["writable"] is False
        assert status["mode"] == "missing", status
        assert "could not be restored" in status["hint"]
        assert not os.path.isdir(os.path.join(wt, repogit._SESSION_GITDIR_NAME))

    def test_reset_failure_restores_dot_and_cleans_session(self, tmp_path, monkeypatch):
        src, wt = _make_standalone_worktree(tmp_path)
        monkeypatch.setattr(repogit, "clone_url_for", lambda repo_key: src)
        _mock_probe_readonly(monkeypatch, os.path.join(wt, ".git"))
        real_run_git = repogit._run_git
        self._fail_clone(monkeypatch, real_run_git, fail_reset=True)
        # clone 不能被拦，只让 reset 失败：单独覆盖 clone 分支
        def _fake(args, *a, **kw):
            if args and args[0] == "clone":
                return real_run_git(args, *a, **kw)
            if len(args) > 4 and args[2:4] == ["reset", "--mixed"]:
                class _R:
                    returncode = 1
                    stderr = "reset boom"
                    stdout = ""
                return _R()
            return real_run_git(args, *a, **kw)

        monkeypatch.setattr(repogit, "_run_git", _fake)

        status = repogit.ensure_worktree_git_writable("gitcode:owner/repo", wt)

        assert status["writable"] is False
        assert status["mode"] == "readonly", status
        assert "rebuild index failed" in status["reason"]
        # .git 目录回滚成功，无残留会话 gitdir（alternates 不会悬空）
        assert os.path.isdir(os.path.join(wt, ".git"))
        assert not os.path.isdir(os.path.join(wt, repogit._SESSION_GITDIR_NAME))
        assert os.path.isfile(os.path.join(wt, "a.txt"))
