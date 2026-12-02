"""Issue #5198：消除「声明可写、实际 EROFS」的半可用态。

同族回归：#4675/#5176/#4800 均为「可写性信号与底层实写不一致」的现象，
本文件用真实 gitdir/FETCH_HEAD 实写探针 + 真实 push 路径覆盖同一根因面。

覆盖：
- 底层写探针同时探测 index/refs/FETCH_HEAD——只有 index.lock 可写而 refs 只读时
  也必须判不可写（信号不得由「工作区可写」推断）；
- 「工作区可写 + gitdir 只读」错配：就地迁移到会话可写 gitdir，迁移后
  GRAPE_GIT_WRITABLE=true 且 add/commit 真实可用；
- 就地迁移失败（worktree 本身不可写）时，注入 GRAPE_GIT_WRITABLE=false /
  GRAPE_GIT_READONLY=true，并自动提供任务私有可写 clone 兜底（origin 指真实远端）。
"""
import errno
import os
import subprocess

import pytest

from src.domains.runtime.engine import repogit


def _git(args, cwd):
    return subprocess.run(["git", "-C", cwd] + args, check=False,
                          capture_output=True, text=True)


def _mock_readonly_prefix(monkeypatch, prefixes):
    real_open = os.open
    if isinstance(prefixes, (str, bytes, os.PathLike)):
        prefixes = [prefixes]
    roots = tuple(os.path.abspath(str(p)) for p in prefixes)

    def _fake_open(path, flags, *args, **kwargs):
        target = os.path.abspath(str(path))
        if any(target == r or target.startswith(r + os.sep) for r in roots):
            raise OSError(errno.EROFS, "Read-only file system")
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", _fake_open)


@pytest.fixture
def worktree(tmp_path, monkeypatch):
    src = tmp_path / "src"
    src.mkdir()
    _git(["init", "-b", "main"], str(src))
    _git(["config", "user.email", "test@example.com"], str(src))
    _git(["config", "user.name", "Test User"], str(src))
    (src / "a.txt").write_text("v1", encoding="utf-8")
    _git(["add", "-A"], str(src))
    _git(["commit", "-m", "init"], str(src))
    monkeypatch.setattr("src.kernel.config.WORKSPACE_DIR", str(tmp_path / "ws"))
    monkeypatch.setattr(repogit, "clone_url_for", lambda repo_key: str(src))
    wt = repogit.ensure_issue_worktree("gitcode:owner/repo", "coding", "5198")
    assert wt and os.path.isdir(wt)
    _git(["config", "user.email", "agent@example.com"], wt)
    _git(["config", "user.name", "Agent"], wt)
    return wt


class TestSignalFromGitdirProbe:
    def test_refs_readonly_detected_even_when_index_lock_writable(self, tmp_path, monkeypatch):
        repo = tmp_path / "standalone"
        repo.mkdir()
        _git(["init", "-b", "main"], str(repo))
        gitdir = os.path.join(str(repo), ".git")
        assert os.path.isdir(os.path.join(gitdir, "refs"))
        refs_root = os.path.join(os.path.abspath(gitdir), "refs")
        real_open = os.open

        def _fake_open(path, flags, *args, **kwargs):
            target = os.path.abspath(str(path))
            # 只让 refs/ 下的写入 EROFS；index.lock / FETCH_HEAD 探针仍可写。
            if target == refs_root or target.startswith(refs_root + os.sep):
                raise OSError(errno.EROFS, "Read-only file system")
            return real_open(path, flags, *args, **kwargs)

        monkeypatch.setattr(os, "open", _fake_open)
        ok, why = repogit.probe_git_write(gitdir)
        assert not ok, "refs 只读而 index.lock 可写时仍必须判 gitdir 不可写"
        assert "refs not writable" in why
        assert "EROFS" in why

    def test_fetch_head_only_readonly_detected(self, tmp_path, monkeypatch):
        repo = tmp_path / "standalone-fetch"
        repo.mkdir()
        _git(["init", "-b", "main"], str(repo))
        gitdir = os.path.join(str(repo), ".git")
        real_open = os.open

        def _fake_open(path, flags, *args, **kwargs):
            # 只让 FETCH_HEAD 落点（同目录临时探针）EROFS；index.lock 与 refs/ 仍可写。
            if os.path.basename(str(path)).startswith(".grape-fetch-probe"):
                raise OSError(errno.EROFS, "Read-only file system")
            return real_open(path, flags, *args, **kwargs)

        monkeypatch.setattr(os, "open", _fake_open)
        ok, why = repogit.probe_git_write(gitdir)
        assert not ok, "FETCH_HEAD 只读时必须判 gitdir 不可写"
        assert "FETCH_HEAD not writable" in why
        assert "EROFS" in why

    def test_workspace_writable_gitdir_readonly_relocates_and_signal_true(
            self, worktree, monkeypatch):
        gitdir = repogit.resolve_gitdir(worktree)
        # 工作区可写、gitdir 只读的错配态。
        _mock_readonly_prefix(monkeypatch, gitdir)
        env = {}
        _prompt, status = repogit.inject_git_write_context(
            {"repo_key": "gitcode:owner/repo", "agent_type": "coding",
             "issue_id": "5198", "worktree_dir": worktree}, env, "base")
        assert status["writable"] is True, status
        assert status["mode"] == "relocated"
        assert env["GRAPE_GIT_WRITABLE"] == "true"
        assert "GRAPE_GIT_READONLY" not in env
        # 信号必须与实测一致：迁移后 add/commit 真实可用。
        with open(os.path.join(worktree, "mismatch.txt"), "w", encoding="utf-8") as f:
            f.write("ok")
        assert _git(["add", "mismatch.txt"], worktree).returncode == 0
        assert _git(["commit", "-m", "issue5198 mismatch"], worktree).returncode == 0


class TestReadonlyFallbackClone:
    def test_relocation_failure_marks_readonly_and_provides_clone(
            self, worktree, monkeypatch):
        gitdir = repogit.resolve_gitdir(worktree)
        _mock_readonly_prefix(monkeypatch, gitdir)
        # worktree 本身无法就地迁移（.git 位于不可改名的只读子挂载）。
        monkeypatch.setattr(
            repogit, "_relocate_gitdir_to_session",
            lambda *a, **kw: {"ok": False, "error": "simulated un-renamable read-only mount"})
        env = {}
        prompt, status = repogit.inject_git_write_context(
            {"repo_key": "gitcode:owner/repo", "agent_type": "coding",
             "issue_id": "5198", "worktree_dir": worktree}, env, "base")
        assert status["writable"] is False
        assert env["GRAPE_GIT_WRITABLE"] == "false"
        assert env["GRAPE_GIT_READONLY"] == "true"
        # 兜底交付通道：任务私有可写 clone。
        clone_dir = env.get(repogit.DELIVERY_CLONE_ENV)
        assert clone_dir and os.path.isdir(clone_dir), env
        assert clone_dir == repogit.delivery_clone_dir_for(worktree)
        assert repogit.probe_git_write(os.path.join(clone_dir, ".git"))[0]
        assert "FALLBACK DELIVERY CLONE" in prompt
        # clone 的 origin 指向真实远端（这里 monkeypatch 为本地 src），push 走既有凭据注入。
        origin = _git(["remote", "get-url", "origin"], clone_dir)
        assert origin.returncode == 0 and origin.stdout.strip().endswith("src")
        # 在私有 clone 内可 add/commit，交付链路真实可用。
        with open(os.path.join(clone_dir, "deliver.txt"), "w", encoding="utf-8") as f:
            f.write("deliver")
        assert _git(["add", "deliver.txt"], clone_dir).returncode == 0
        r = _git(["commit", "-m", "issue5198 fallback"], clone_dir)
        assert r.returncode == 0, r.stderr

    def test_clone_reuses_existing_writable_delivery_clone(self, worktree, tmp_path):
        first = repogit.create_task_private_clone(
            "gitcode:owner/repo", worktree, branch="feat/issue-5198")
        assert first["ok"], first
        marker = os.path.join(first["dir"], "marker.txt")
        with open(marker, "w", encoding="utf-8") as f:
            f.write("keep")
        # 复用路径也必须重新校验/修复 origin：先植入一个失效 origin。
        stale = str(tmp_path / "stale-origin")
        assert _git(["remote", "set-url", "origin", stale], first["dir"]).returncode == 0
        second = repogit.create_task_private_clone(
            "gitcode:owner/repo", worktree, branch="feat/issue-5198")
        assert second["ok"] and second["dir"] == first["dir"]
        assert os.path.isfile(marker), "可用的私有 clone 必须复用，不重建丢内容"
        origin = _git(["remote", "get-url", "origin"], second["dir"])
        assert origin.stdout.strip() == repogit.clone_url_for("gitcode:owner/repo")

    def test_set_origin_failure_is_fail_closed(self, worktree, monkeypatch):
        real_run = repogit._run_git

        def _fail_seturl(args, **kwargs):
            if "set-url" in args and "origin" in args:
                return subprocess.CompletedProcess(["git"] + list(args), 1, "",
                                                   "remote set-url boom")
            return real_run(args, **kwargs)

        monkeypatch.setattr(repogit, "_run_git", _fail_seturl)
        out = repogit.create_task_private_clone(
            "gitcode:owner/repo", worktree, branch="feat/issue-5198")
        assert out["ok"] is False, out
        assert "origin repair failed" in out["reason"]
        assert not os.path.exists(repogit.delivery_clone_dir_for(worktree)), \
            "set-url 失败必须清理新建交付 clone，不得留下 push 必失败的半可用态"

    def test_delivery_clone_push_path_uses_real_remote(self, tmp_path, monkeypatch):
        bare = tmp_path / "remote.git"
        subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True,
                       capture_output=True, text=True)
        seed = tmp_path / "seed"
        seed.mkdir()
        _git(["init", "-b", "main"], str(seed))
        _git(["config", "user.email", "test@example.com"], str(seed))
        _git(["config", "user.name", "Test User"], str(seed))
        (seed / "a.txt").write_text("v1", encoding="utf-8")
        _git(["add", "-A"], str(seed))
        _git(["commit", "-m", "init"], str(seed))
        _git(["remote", "add", "origin", str(bare)], str(seed))
        assert _git(["push", "-u", "origin", "main"], str(seed)).returncode == 0
        ws = tmp_path / "ws"
        ws.mkdir()
        monkeypatch.setattr(repogit, "clone_url_for", lambda repo_key: str(bare))
        monkeypatch.setattr(repogit, "repo_base_dir", lambda repo_key: None)
        out = repogit.create_task_private_clone(
            "gitcode:owner/repo", str(ws / "issue-5198"),
            branch="feat/issue-5198", base_branch="main")
        assert out["ok"], out
        clone_dir = out["dir"]
        assert _git(["remote", "get-url", "origin"], clone_dir).stdout.strip() == str(bare)
        with open(os.path.join(clone_dir, "deliver.txt"), "w", encoding="utf-8") as f:
            f.write("deliver")
        assert _git(["add", "deliver.txt"], clone_dir).returncode == 0
        assert _git(["commit", "-m", "issue5198 push"], clone_dir).returncode == 0
        pushed = _git(["push", "-u", "origin", "feat/issue-5198"], clone_dir)
        assert pushed.returncode == 0, pushed.stderr
        verify = _git(["--git-dir", str(bare), "rev-parse", "--verify",
                       "refs/heads/feat/issue-5198"], str(tmp_path))
        assert verify.returncode == 0, "交付 clone push 后真实远端必须存在 PR head 分支"

class TestProbeSemanticsPreserved:
    def test_probe_path_writable_fails_when_residual_cannot_be_removed(
            self, tmp_path, monkeypatch):
        """既有 probe_path_writable 语义：建文件成功但 unlink 失败仍判不可写（#5198 复审）。"""
        target = tmp_path / "dir"
        target.mkdir()
        real_unlink = os.unlink

        def _fail_unlink(path, *args, **kwargs):
            if os.path.basename(str(path)).startswith(".grape-write-probe"):
                raise OSError(errno.EACCES, "Permission denied")
            return real_unlink(path, *args, **kwargs)

        monkeypatch.setattr(os, "unlink", _fail_unlink)
        ok, why = repogit.probe_path_writable(str(target))
        assert not ok, "残留探针无法删除时必须保持既有「不可写」判定，不得放宽"
        assert "Permission" in why or "EACCES" in why

    def test_detached_head_fallback_uses_base_branch(self, tmp_path, monkeypatch):
        """detached HEAD 时兜底 clone 回退到 base_branch，不停在默认分支（#5198 复审）。"""
        src = tmp_path / "src"
        src.mkdir()
        _git(["init", "-b", "main"], str(src))
        _git(["config", "user.email", "test@example.com"], str(src))
        _git(["config", "user.name", "Test User"], str(src))
        (src / "a.txt").write_text("v1", encoding="utf-8")
        _git(["add", "-A"], str(src))
        _git(["commit", "-m", "init"], str(src))
        monkeypatch.setattr(repogit, "clone_url_for", lambda repo_key: str(src))
        monkeypatch.setattr(repogit, "repo_base_dir", lambda repo_key: None)
        ws = tmp_path / "ws"
        ws.mkdir()
        out = repogit.create_task_private_clone(
            "gitcode:owner/repo", str(ws / "issue-5198"),
            branch="HEAD", base_branch="main")
        assert out["ok"], out
        assert out["branch"] == "main"
        cur = _git(["rev-parse", "--abbrev-ref", "HEAD"], out["dir"])
        assert cur.stdout.strip() == "main"
