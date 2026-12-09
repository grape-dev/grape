"""Issue #6014：预置 coding worktree 的 gitdir 落在只读共享基线卷（codebase）。

复现：bare mirror `.../codebase` 里的 linked worktree admin dir
（`codebase/worktrees/<agent>`）在预置会话中被只读挂载；运行时进程内的写探测
因挂载命名空间/uid 差异仍可能看见可写，于是旧逻辑不迁移，会话内
`fetch/commit/checkout` 报 `Read-only file system`（`FETCH_HEAD`/`index.lock`）。

覆盖：
- 复用预置 worktree 时，gitdir 位于共享 codebase 即主动迁到工作区内的会话 gitdir
  （`.git-session`），不依赖进程内写探测；
- 迁移后 fetch（写 FETCH_HEAD）/commit 可用，且对象库经 alternates 共享；
- 迁移同时把 `refs/grape-preserved/*`（分叉自愈保底引用）同步进会话 gitdir；
- 迁移失败（验收 5）：探测可写时回落 native 且失败原因/降级 hint 可观测；探测只读时
  回落既有只读降级；
- 会话启动把迁移失败原因透出到 `GRAPE_GIT_PRESET_RELOCATE_*` env 与提示（status 或
  工作区标记两条来源）；
- `prefer_session=False` 与 `GRAPE_PRESET_GITDIR_SESSION=0` 保持原 native 行为（可回滚）；
- 已是会话 gitdir 时不重复迁移。
"""
import errno
import os
import subprocess

import pytest

from src.domains.runtime.engine import repogit

REPO = "gitcode:owner/repo"


def _git(args, cwd):
    return subprocess.run(["git", "-C", cwd] + args, capture_output=True, text=True)


def _mock_readonly_prefix(monkeypatch, prefixes):
    """让进程内 `os.open` 对 prefixes 下的路径报 EROFS（模拟只读共享卷）。

    仅影响 repogit 的显式写探测；git 子进程不受影响，便于构造「探测只读 →
    回落既有降级」的分支。
    """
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


def test_relocate_syncs_preserved_refs_into_session_gitdir(workspace):
    """迁移必须把 `refs/grape-preserved/*`（分叉自愈保底引用）同步进会话 gitdir。"""
    _src, wt = workspace
    base = repogit.repo_base_dir(REPO)
    gitdir = repogit.resolve_gitdir(wt)
    common = repogit.git_common_dir(gitdir)
    head = _git(["rev-parse", "HEAD"], wt).stdout.strip()
    # 模拟分叉自愈在共享 base 落盘的保底引用
    r = _git(["update-ref", "refs/grape-preserved/6014-preserved", head], base)
    assert r.returncode == 0, r.stderr

    moved = repogit._relocate_gitdir_to_session(REPO, wt, gitdir, common)
    assert moved.get("ok"), moved
    session = moved["gitdir"]
    got = _git(["rev-parse", "refs/grape-preserved/6014-preserved"], session)
    assert got.returncode == 0, got.stderr
    assert got.stdout.strip() == head


def test_preset_relocate_failure_falls_back_to_writable_probe(workspace, monkeypatch):
    """[验收5] 迁移失败但进程探测可写 → 回落 native 且失败原因可观测。"""
    _src, wt = workspace
    native_gitdir = repogit.resolve_gitdir(wt)
    monkeypatch.setattr(
        repogit, "_relocate_gitdir_to_session",
        lambda *a, **k: {"ok": False, "error": "simulated relocation failure"})

    status = repogit.ensure_worktree_git_writable(REPO, wt, prefer_session=True)

    assert status["writable"] is True
    assert status["mode"] == "native"
    assert repogit.resolve_gitdir(wt) == native_gitdir
    assert status.get("preset_gitdir_relocation_failed") is True
    assert "simulated relocation failure" in status.get(
        "preset_gitdir_relocation_error", "")
    assert status.get("hint")
    assert "Read-only" in status["hint"]


def test_preset_relocate_failure_falls_back_to_readonly_degrade(workspace, monkeypatch):
    """[验收5] 迁移失败且探测只读 → 回落既有只读降级，reason 带失败原因。"""
    _src, wt = workspace
    gitdir = repogit.resolve_gitdir(wt)
    monkeypatch.setattr(
        repogit, "_relocate_gitdir_to_session",
        lambda *a, **k: {"ok": False, "error": "simulated relocation failure"})
    _mock_readonly_prefix(monkeypatch, gitdir)

    status = repogit.ensure_worktree_git_writable(REPO, wt, prefer_session=True)

    assert status["writable"] is False
    assert status["mode"] == "readonly"
    assert "simulated relocation failure" in status["reason"]
    assert status.get("hint")


def test_inject_surfaces_preset_relocation_failure_env(workspace, monkeypatch):
    """[风险可观测] 会话启动把 status 里的迁移失败原因透出到 env/prompt。"""
    _src, wt = workspace
    monkeypatch.setattr(repogit, "repo_binding_status",
                        lambda repo_key, workdir: {"ok": True})
    monkeypatch.setattr(
        repogit, "ensure_worktree_git_writable",
        lambda repo_key, workdir, token="", **kw: {
            "writable": True, "mode": "native",
            "gitdir": repogit.resolve_gitdir(workdir), "common_dir": "",
            "reason": "", "hint": "preset relocation failed: boom",
            "preset_gitdir_relocation_failed": True,
            "preset_gitdir_relocation_error": "boom"})

    env = {}
    prompt, status = repogit.inject_git_write_context(
        {"repo_key": REPO, "agent_type": "coding", "issue_id": "6014",
         "worktree_dir": wt}, env, "base prompt")

    assert status["writable"] is True
    assert env.get("GRAPE_GIT_PRESET_RELOCATE_FAILED") == "true"
    assert "boom" in env.get("GRAPE_GIT_PRESET_RELOCATE_ERROR", "")
    assert "relocation" in prompt.lower()
    assert "Read-only" in prompt


def test_inject_surfaces_preset_failure_from_workspace_marker(workspace, monkeypatch):
    """[风险可观测] 复用建树落盘的失败标记也能被会话启动读到（跨进程路径）。"""
    _src, wt = workspace
    repogit._write_workspace_marker(
        wt, "6014", "coding",
        preset_gitdir_relocation_failed=True,
        preset_gitdir_relocation_error="marker boom")
    monkeypatch.setattr(repogit, "repo_binding_status",
                        lambda repo_key, workdir: {"ok": True})
    monkeypatch.setattr(
        repogit, "ensure_worktree_git_writable",
        lambda repo_key, workdir, token="", **kw: {
            "writable": True, "mode": "native",
            "gitdir": repogit.resolve_gitdir(workdir), "common_dir": "",
            "reason": "", "hint": ""})

    env = {}
    prompt, _status = repogit.inject_git_write_context(
        {"repo_key": REPO, "agent_type": "coding", "issue_id": "6014",
         "worktree_dir": wt}, env, "base prompt")

    assert env.get("GRAPE_GIT_PRESET_RELOCATE_FAILED") == "true"
    assert "marker boom" in env.get("GRAPE_GIT_PRESET_RELOCATE_ERROR", "")
    assert "Read-only" in prompt
