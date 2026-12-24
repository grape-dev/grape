"""Issue #7064：GRAPE_GIT_DIR 指向 gitdir 而非 worktree 根，检出校验易误判。

修复口径：装配层把 `GRAPE_GIT_DIR` 与新增的 `GRAPE_WORKTREE_DIR` 都注入为
worktree 根，并在装配后用 `git -C <工作区> rev-parse --is-inside-work-tree`
自检；探针 false 但 case 目录仍是有效 worktree 时标 recovered（不判 absent），
真正不可用才降级为工作区缺失。
"""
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
    wt = repogit.ensure_issue_worktree(REPO, "coding", "7064")
    assert wt and os.path.isdir(wt)
    return remote, wt


def _inject(wt, ag="coding"):
    env = {}
    prompt, status = repogit.inject_git_write_context(
        {"repo_key": REPO, "agent_type": ag, "issue_id": "7064",
         "worktree_dir": wt}, env, "base prompt")
    return env, prompt, status


def test_writable_session_injects_worktree_root_and_selfcheck_passes(workspace):
    _remote, wt = workspace
    env, _prompt, status = _inject(wt)

    root = os.path.abspath(wt)
    assert env["GRAPE_GIT_DIR"] == root
    assert env["GRAPE_WORKTREE_DIR"] == root
    r = _git(["rev-parse", "--is-inside-work-tree"], env["GRAPE_GIT_DIR"])
    assert r.stdout.strip() == "true"
    assert env["GRAPE_GIT_WORKTREE_CHECK"] == "ok"
    # 真实 gitdir（会话迁移后的 .git-session）仍在 status 中，不与检出根混同。
    assert status["gitdir"] != root


def test_selfcheck_recovers_rev_parse_false_but_valid_worktree(workspace):
    _remote, wt = workspace
    gitdir = repogit.resolve_gitdir(wt)
    assert gitdir and gitdir != os.path.abspath(wt)

    check = repogit.worktree_checkout_selfcheck(wt, injected_dir=gitdir)

    # 注入 admin gitdir 时探针为 false，但 case 目录本身是有效 worktree → recovered。
    assert check["inside"] is False
    assert check["state"] == "recovered"
    assert check["ok"] is True
    assert gitdir in check["reason"]


def test_selfcheck_missing_for_non_worktree_dir(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()

    check = repogit.worktree_checkout_selfcheck(str(plain))

    assert check["state"] == "missing"
    assert check["ok"] is False


def test_writable_session_degrades_when_selfcheck_missing(workspace, monkeypatch):
    _remote, wt = workspace
    monkeypatch.setattr(
        repogit, "worktree_checkout_selfcheck",
        lambda *a, **k: {"ok": False, "state": "missing",
                         "reason": "injected root is not a worktree"})

    env, prompt, status = _inject(wt)

    assert env["GRAPE_GIT_WRITABLE"] == "false"
    assert env["GRAPE_GIT_WORKSPACE_MISSING"] == "true"
    assert env["GRAPE_GIT_WORKTREE_CHECK"] == "failed"
    assert env["GRAPE_GIT_DIR"] == ""
    assert env["GRAPE_WORKTREE_DIR"] == ""
    assert status["mode"] == "missing"
    assert "workspace git dir is MISSING" in prompt

def test_missing_worktree_clears_stale_worktree_env(tmp_path):
    env = {"GRAPE_GIT_DIR": "/stale", "GRAPE_WORKTREE_DIR": "/stale",
           "GRAPE_GIT_WORKTREE_CHECK": "ok",
           "GRAPE_GIT_WORKTREE_CHECK_REASON": "stale"}
    _prompt, status = repogit.inject_git_write_context(
        {"repo_key": REPO, "agent_type": "coding", "issue_id": "7064",
         "worktree_dir": str(tmp_path / "missing")}, env, "base prompt")

    assert env["GRAPE_GIT_DIR"] == ""
    assert env["GRAPE_WORKTREE_DIR"] == ""
    assert "GRAPE_GIT_WORKTREE_CHECK" not in env
    assert "GRAPE_GIT_WORKTREE_CHECK_REASON" not in env
    assert status == {}
