import errno
import os
import subprocess

import pytest

from src.domains.runtime.engine import repogit

REPO = "gitcode:owner/repo"


def _git(args, cwd):
    return subprocess.run(["git", "-C", cwd] + args, capture_output=True, text=True)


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
    assert os.path.abspath(gitdir).startswith(
        os.path.abspath(repogit.repo_base_dir(REPO)) + os.sep)
    assert repogit.gitdir_in_shared_base(REPO, gitdir)


def test_reuse_relocates_preset_gitdir_out_of_shared_base(workspace):
    _src, wt = workspace
    native_gitdir = repogit.resolve_gitdir(wt)

    wt2 = repogit.ensure_issue_worktree(REPO, "coding", "6014")
    assert wt2 == wt
    session = os.path.join(wt, repogit._SESSION_GITDIR_NAME)
    assert repogit.resolve_gitdir(wt) == session
    with open(os.path.join(wt, ".git"), encoding="utf-8") as f:
        assert session in f.read()

    assert not repogit.gitdir_in_shared_base(REPO, session)
    with open(os.path.join(session, "objects", "info", "alternates"),
              encoding="utf-8") as f:
        assert os.path.join(repogit.repo_base_dir(REPO), "objects") in f.read()

    r = _git(["fetch", "origin", "main"], wt)
    assert r.returncode == 0, r.stderr
    assert os.path.isfile(os.path.join(session, "FETCH_HEAD"))
    r = _git(["commit", "--allow-empty", "-m", "preset session gitdir"], wt)
    assert r.returncode == 0, r.stderr
    assert os.path.isfile(os.path.join(session, "index"))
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
    status = repogit.ensure_worktree_git_writable(REPO, wt)
    assert status["mode"] == "native"
    assert repogit.resolve_gitdir(wt) == native_gitdir

    status = repogit.ensure_worktree_git_writable(REPO, wt, prefer_session=True)
    assert status["writable"] is True
    assert status["mode"] == "relocated"
    assert repogit.resolve_gitdir(wt) == os.path.join(wt, repogit._SESSION_GITDIR_NAME)


def test_relocate_syncs_preserved_refs_into_session_gitdir(workspace):
    _src, wt = workspace
    base = repogit.repo_base_dir(REPO)
    gitdir = repogit.resolve_gitdir(wt)
    common = repogit.git_common_dir(gitdir)
    head = _git(["rev-parse", "HEAD"], wt).stdout.strip()
    r = _git(["update-ref", "refs/grape-preserved/6014-preserved", head], base)
    assert r.returncode == 0, r.stderr

    moved = repogit._relocate_gitdir_to_session(REPO, wt, gitdir, common)
    assert moved.get("ok"), moved
    session = moved["gitdir"]
    got = _git(["rev-parse", "refs/grape-preserved/6014-preserved"], session)
    assert got.returncode == 0, got.stderr
    assert got.stdout.strip() == head


def test_preset_relocate_failure_falls_back_to_writable_probe(workspace, monkeypatch):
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
