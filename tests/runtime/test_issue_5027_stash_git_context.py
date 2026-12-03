"""Issue #5027：共享 worktree 中 `grape git stash` 记录不可见/可被串台取走。

覆盖：
- Git 上下文单一出口：`resolve_git_context` 对同一工作区给出唯一
  `refs/stash` 落点，push/list/show/pop 同源。
- 多 worktree 共享 `refs/stash` → 迁移到会话独立 gitdir 隔离（对象仍共享），
  push→list→show→pop 可见且可恢复，他工作区看不到本条记录。
- stash 元数据不可写 → fail-closed：保持工作区原样、不禁用 git 写、给出
  `git diff` 存补丁的降级路径，不出现「先清空再失败」。
"""
import os
import subprocess

import pytest

from src.domains.runtime.engine import repogit


def _git(args, cwd):
    return subprocess.run(["git", "-C", cwd] + args, capture_output=True, text=True)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    src = tmp_path / "src"
    src.mkdir()
    _git(["init", "-b", "main"], str(src))
    _git(["config", "user.email", "test@example.com"], str(src))
    _git(["config", "user.name", "Test User"], str(src))
    (src / "src").mkdir()
    (src / "src" / "a.txt").write_text("v1\n", encoding="utf-8")
    _git(["add", "-A"], str(src))
    _git(["commit", "-m", "init"], str(src))
    monkeypatch.setattr("src.kernel.config.WORKSPACE_DIR", str(tmp_path / "ws"))
    monkeypatch.setattr(repogit, "clone_url_for", lambda repo_key: str(src))
    return src


@pytest.fixture
def worktree(repo):
    wt = repogit.ensure_issue_worktree("gitcode:owner/repo", "coding", "5027")
    assert wt and os.path.isdir(wt)
    _git(["config", "user.email", "agent@example.com"], wt)
    _git(["config", "user.name", "Agent"], wt)
    return wt


class TestGitContext:
    def test_linked_worktree_stash_is_shared_common(self, worktree):
        ctx = repogit.resolve_git_context(worktree)
        assert ctx["mode"] in ("linked", "native")
        assert ctx["gitdir"] and ctx["common_dir"]
        assert ctx["stash_ref"]
        # 单 worktree 场景 stash 落在共享 common，没有其它工作区可串台
        assert ctx["stash_shared"] is True
        assert ctx["stash_writable"] is True
        assert ctx["other_worktrees"] == []

    def test_native_single_worktree_keeps_status_shape(self, worktree):
        status = repogit.ensure_worktree_git_writable("gitcode:owner/repo", worktree)
        assert status["writable"] is True
        assert status["mode"] == "native"
        assert "stash_disabled" not in status


class TestSharedStashIsolation:
    def _make_two_worktrees(self, repo):
        wt1 = repogit.ensure_issue_worktree("gitcode:owner/repo", "coding", "5001")
        assert wt1
        # 第二个工作区创建后即与 wt1 共享 common；建树时会先行隔离自身
        wt2 = repogit.ensure_issue_worktree("gitcode:owner/repo", "coding", "5002")
        assert wt2
        _git(["config", "user.email", "agent@example.com"], wt1)
        _git(["config", "user.name", "Agent"], wt1)
        _git(["config", "user.email", "agent@example.com"], wt2)
        _git(["config", "user.name", "Agent"], wt2)
        return wt1, wt2

    def test_shared_stash_relocates_and_roundtrips(self, repo):
        wt1, wt2 = self._make_two_worktrees(repo)
        # wt1 仍是共享 gitdir（native），此时 stash 与其它工作区串台
        before = repogit.resolve_git_context(wt1)
        assert before["stash_shared"] is True
        assert before["other_worktrees"], "第二个工作区应被识别为共享方"

        status = repogit.ensure_worktree_git_writable("gitcode:owner/repo", wt1)
        assert status["writable"] is True, status
        assert status["mode"] == "relocated", status
        assert status.get("stash_isolated") is True
        session = status["gitdir"]
        assert session == os.path.join(wt1, repogit._SESSION_GITDIR_NAME)
        with open(os.path.join(wt1, ".git"), encoding="utf-8") as f:
            assert session in f.read()

        # 迁移后 stash 上下文唯一且在本工作区（不再共享 common）
        after = repogit.resolve_git_context(wt1)
        assert after["stash_shared"] is False
        assert after["stash_writable"] is True
        assert os.path.realpath(after["stash_ref"]).startswith(
            os.path.realpath(session) + os.sep)

        target = os.path.join(wt1, "src", "a.txt")
        with open(target, "a", encoding="utf-8") as f:
            f.write("wip-5027\n")
        assert _git(["stash", "push", "--", "src"], wt1).returncode == 0
        listing = _git(["stash", "list"], wt1)
        assert listing.returncode == 0, listing.stderr
        assert "WIP on" in listing.stdout
        shown = _git(["stash", "show", "-p"], wt1)
        assert shown.returncode == 0, shown.stderr
        assert "wip-5027" in shown.stdout
        # 其它工作区看不到本次记录（不串台）
        other = _git(["stash", "list"], wt2)
        assert other.returncode == 0, other.stderr
        assert "wip-5027" not in other.stdout
        assert _git(["stash", "pop"], wt1).returncode == 0
        with open(target, encoding="utf-8") as f:
            assert "wip-5027" in f.read()


class TestStashFailClosed:
    def test_unwritable_stash_ref_disables_stash_without_touching_worktree(
            self, worktree, tmp_path, monkeypatch):
        stash_dir = tmp_path / "ro-stash"
        stash_dir.mkdir()
        real_git_path = repogit._git_path
        real_probe = repogit.probe_path_writable

        def fake_git_path(wt_dir, name, token=""):
            if name == "refs/stash":
                return str(stash_dir / "stash")
            return real_git_path(wt_dir, name, token=token)

        def fake_probe(path):
            if os.path.abspath(path) == str(stash_dir):
                return False, "Read-only file system"
            return real_probe(path)

        monkeypatch.setattr(repogit, "_git_path", fake_git_path)
        monkeypatch.setattr(repogit, "probe_path_writable", fake_probe)

        with open(os.path.join(worktree, "keep.txt"), "w", encoding="utf-8") as f:
            f.write("do-not-lose")
        status = repogit.ensure_worktree_git_writable("gitcode:owner/repo", worktree)
        assert status["writable"] is True
        assert status.get("stash_disabled") is True
        assert "git diff" in status.get("hint", "")
        # fail-closed：不清空工作区、不迁移
        with open(os.path.join(worktree, "keep.txt"), encoding="utf-8") as f:
            assert f.read() == "do-not-lose"
        assert not os.path.isdir(os.path.join(worktree, repogit._SESSION_GITDIR_NAME))

    def test_inject_marks_stash_disabled(self, worktree, monkeypatch):
        monkeypatch.setattr(
            repogit, "ensure_worktree_git_writable",
            lambda *a, **kw: {"writable": True, "mode": "native",
                              "gitdir": repogit.resolve_gitdir(worktree),
                              "common_dir": "", "reason": "",
                              "hint": "use git diff",
                              "stash_disabled": True,
                              "stash_reason": "refs/stash not writable"})
        env = {}
        prompt, status = repogit.inject_git_write_context(
            {"repo_key": "gitcode:owner/repo", "agent_type": "coding",
             "issue_id": "5027", "worktree_dir": worktree}, env, "base prompt")
        assert status["writable"] is True
        assert env["GRAPE_GIT_STASH_DISABLED"] == "true"
        assert env["GRAPE_GIT_STASH_DISABLED_REASON"]
        assert "git stash is DISABLED" in prompt
        assert "git diff" in prompt