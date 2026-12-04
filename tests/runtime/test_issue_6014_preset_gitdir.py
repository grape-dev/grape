"""Issue #6014：预置 coding worktree 的 gitdir 落在只读共享基线卷（codebase）。

复现：bare mirror `.../codebase` 里的 linked worktree admin dir
（`codebase/worktrees/<agent>`）在预置会话中被只读挂载；运行时进程内的写探测
因挂载命名空间/uid 差异仍可能看见可写，于是旧逻辑不迁移，会话内
`fetch/commit/checkout` 报 `Read-only file system`（`FETCH_HEAD`/`index.lock`）。

覆盖：
- 复用预置 worktree 时，gitdir 位于共享 codebase 即主动迁到工作区内的会话 gitdir
  （`.git-session`），不依赖进程内写探测；
- 迁移后 fetch（写 FETCH_HEAD）/commit 可用，且对象库经 alternates 共享；
- `prefer_session=False` 与 `GRAPE_PRESET_GITDIR_SESSION=0` 保持原 native 行为（可回滚）；
- 已是会话 gitdir 时不重复迁移。
"""
import os
import subprocess

import pytest

from src.domains.runtime.engine import repogit

REPO = "gitcode:owner/repo"


def _git(args, cwd):
    return subprocess.run(["git", "-C", cwd] + args, capture_output=True, text=True)


def _src_repo(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    _git(["init", "-b", "main"], str(src))
    _git(["config", "user.email", "test@example.com"], str(src))
    _git(["config", "user.name", "Test User"], str(src))
    (src / "a.txt").write_text("v1", encoding="utf-8")
    _git(["add", "-A"], str(src))
    assert _git(["commit", "-m", "init"], str(src)).returncode == 0
    return src


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    src = _src_repo(tmp_path)
    monkeypatch.setattr("src.kernel.config.WORKSPACE_DIR", str(tmp_path / "ws"))
    monkeypatch.setattr(repogit, "clone_url_for", lambda repo_key: str(src))
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Test User")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "test@example.com")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "Test User")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "test@example.com")
    wt = repogit.ensure_issue_worktree(REPO, "coding", "6014")
    assert wt and os.path.isdir(wt)
    return src, wt


def test_preset_gitdir_lives_in_shared_base(workspace):
    _src, wt = workspace
    gitdir = repogit.resolve_gitdir(wt)
    # 复现前提：bare mirror 的 linked worktree admin dir 落在共享 codebase 内
    assert os.path.abspath(gitdir).startswith(
        os.path.abspath(repogit.repo_base_dir(REPO)) + os.sep)
    assert repogit.gitdir_in_shared_base(REPO, gitdir)


def test_reuse_relocates_preset_gitdir_out_of_shared_base(workspace):
    _src, wt = workspace
    native_gitdir = repogit.resolve_gitdir(wt)

    # 第二次 ensure = 复用预置 worktree（此时 gitdir 仍在共享 codebase）
    wt2 = repogit.ensure_issue_worktree(REPO, "coding", "6014")
    assert wt2 == wt
    session = os.path.join(wt, repogit._SESSION_GITDIR_NAME)
    assert repogit.resolve_gitdir(wt) == session
    with open(os.path.join(wt, ".git"), encoding="utf-8") as f:
        assert session in f.read()

    # 迁移后 gitdir 脱离共享 codebase；对象库经 alternates 共享
    assert not repogit.gitdir_in_shared_base(REPO, session)
    with open(os.path.join(session, "objects", "info", "alternates"),
              encoding="utf-8") as f:
        assert os.path.join(repogit.repo_base_dir(REPO), "objects") in f.read()

    # fetch 写 FETCH_HEAD / commit 均落在会话 gitdir，不再 Read-only
    r = _git(["fetch", "origin", "main"], wt)
    assert r.returncode == 0, r.stderr
    assert os.path.isfile(os.path.join(session, "FETCH_HEAD"))
    r = _git(["commit", "--allow-empty", "-m", "preset session gitdir"], wt)
    assert r.returncode == 0, r.stderr
    assert os.path.isfile(os.path.join(session, "index"))
    # 原 native admin dir 不再被使用（迁移后 .git 已切走）
    assert repogit.resolve_gitdir(wt) != native_gitdir


def test_reuse_keeps_native_when_preference_disabled(workspace, monkeypatch):
    _src, wt = workspace
    native_gitdir = repogit.resolve_gitdir(wt)
    monkeypatch.setenv("GRAPE_PRESET_GITDIR_SESSION", "0")

    wt2 = repogit.ensure_issue_worktree(REPO, "coding", "6014")
    assert wt2 == wt
    assert repogit.resolve_gitdir(wt) == native_gitdir


def test_already_session_gitdir_is_not_relocated_again(workspace):
    _src, wt = workspace
    first = repogit.ensure_issue_worktree(REPO, "coding", "6014")
    session = os.path.join(first, repogit._SESSION_GITDIR_NAME)
    assert repogit.resolve_gitdir(first) == session

    second = repogit.ensure_issue_worktree(REPO, "coding", "6014")
    assert second == first
    assert repogit.resolve_gitdir(second) == session


def test_prefer_session_is_opt_in_for_direct_probe(workspace):
    _src, wt = workspace
    native_gitdir = repogit.resolve_gitdir(wt)
    # 默认（非复用入口）保持 native 行为不变
    status = repogit.ensure_worktree_git_writable(REPO, wt)
    assert status["mode"] == "native"
    assert repogit.resolve_gitdir(wt) == native_gitdir

    status = repogit.ensure_worktree_git_writable(REPO, wt, prefer_session=True)
    assert status["writable"] is True
    assert status["mode"] == "relocated"
    assert repogit.resolve_gitdir(wt) == os.path.join(wt, repogit._SESSION_GITDIR_NAME)