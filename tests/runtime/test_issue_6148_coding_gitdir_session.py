import os
import subprocess

import pytest

from src.domains.runtime.engine import repogit

REPO = "gitcode:owner/repo"


def _git(args, cwd):
    return subprocess.run(["git", "-C", cwd] + args, capture_output=True, text=True)


def _seed_remote(tmp_path):
    seed = tmp_path / "seed"
    seed.mkdir()
    _git(["init", "-b", "main"], str(seed))
    _git(["config", "user.email", "test@example.com"], str(seed))
    _git(["config", "user.name", "Test User"], str(seed))
    (seed / "a.txt").write_text("v1", encoding="utf-8")
    _git(["add", "-A"], str(seed))
    assert _git(["commit", "-m", "init"], str(seed)).returncode == 0
    remote = tmp_path / "remote.git"
    _git(["init", "--bare", "-b", "main", str(remote)], str(tmp_path))
    _git(["remote", "add", "origin", str(remote)], str(seed))
    assert _git(["push", "origin", "main"], str(seed)).returncode == 0
    return seed, remote


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    _seed, remote = _seed_remote(tmp_path)
    monkeypatch.setattr("src.kernel.config.WORKSPACE_DIR", str(tmp_path / "ws"))
    monkeypatch.setattr(repogit, "clone_url_for", lambda repo_key: str(remote))
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Test User")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "test@example.com")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "Test User")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "test@example.com")
    monkeypatch.setenv("GRAPE_PRESET_GITDIR_SESSION", "1")
    wt = repogit.ensure_issue_worktree(REPO, "coding", "6148")
    assert wt and os.path.isdir(wt)
    return remote, wt


def _inject(wt, agent_type="coding"):
    env = {}
    prompt, status = repogit.inject_git_write_context(
        {"repo_key": REPO, "agent_type": agent_type, "issue_id": "6148",
         "worktree_dir": wt}, env, "base prompt")
    return env, prompt, status


def test_new_worktree_starts_inside_shared_base(workspace):
    _remote, wt = workspace
    gitdir = repogit.resolve_gitdir(wt)
    assert repogit.gitdir_in_shared_base(REPO, gitdir)


def test_coding_new_worktree_relocates_at_session_start(workspace):
    _remote, wt = workspace
    env, _prompt, status = _inject(wt)

    session = os.path.join(wt, repogit._SESSION_GITDIR_NAME)
    assert repogit.resolve_gitdir(wt) == session
    assert not repogit.gitdir_in_shared_base(REPO, session)
    assert status.get("writable") is True
    assert env.get("GRAPE_GIT_WRITABLE") == "true"
    assert env.get("GRAPE_GIT_DIR") == os.path.abspath(wt)
    assert env.get("GRAPE_WORKTREE_DIR") == os.path.abspath(wt)
    assert status.get("gitdir") == session
    with open(os.path.join(session, "objects", "info", "alternates"),
              encoding="utf-8") as f:
        assert os.path.join(repogit.repo_base_dir(REPO), "objects") in f.read()


def test_relocated_coding_gitdir_supports_write_chain(workspace):
    remote, wt = workspace
    _inject(wt)

    r = _git(["config", "user.name", "Session User"], wt)
    assert r.returncode == 0, r.stderr
    assert _git(["config", "user.name"], wt).stdout.strip() == "Session User"
    r = _git(["checkout", "-b", "feat/issue-6148-write-check"], wt)
    assert r.returncode == 0, r.stderr
    with open(os.path.join(wt, "b.txt"), "w", encoding="utf-8") as f:
        f.write("session write\n")
    r = _git(["add", "b.txt"], wt)
    assert r.returncode == 0, r.stderr
    r = _git(["commit", "-m", "session gitdir write"], wt)
    assert r.returncode == 0, r.stderr
    r = _git(["push", "origin", "feat/issue-6148-write-check"], wt)
    assert r.returncode == 0, r.stderr
    assert _git(["rev-parse", "--verify", "refs/heads/feat/issue-6148-write-check"],
                str(remote)).returncode == 0


def test_qa_worktree_not_relocated_at_session_start(tmp_path, monkeypatch):
    _seed, remote = _seed_remote(tmp_path)
    monkeypatch.setattr("src.kernel.config.WORKSPACE_DIR", str(tmp_path / "ws"))
    monkeypatch.setattr(repogit, "clone_url_for", lambda repo_key: str(remote))
    monkeypatch.setenv("GRAPE_PRESET_GITDIR_SESSION", "1")
    wt = repogit.ensure_issue_worktree(REPO, "qa", "6148")
    assert wt and os.path.isdir(wt)
    native = repogit.resolve_gitdir(wt)
    assert repogit.gitdir_in_shared_base(REPO, native)

    _env, _prompt, _status = _inject(wt, agent_type="qa")

    assert repogit.resolve_gitdir(wt) == native
    assert repogit.gitdir_in_shared_base(REPO, repogit.resolve_gitdir(wt))


def test_session_relocation_respects_rollback_flag(workspace, monkeypatch):
    _remote, wt = workspace
    native = repogit.resolve_gitdir(wt)
    monkeypatch.setenv("GRAPE_PRESET_GITDIR_SESSION", "0")

    _env, _prompt, _status = _inject(wt)

    assert repogit.resolve_gitdir(wt) == native
    assert repogit.gitdir_in_shared_base(REPO, repogit.resolve_gitdir(wt))
