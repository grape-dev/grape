import ast
import errno
import inspect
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
def remote_worktree(tmp_path, monkeypatch):
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(remote)], check=True,
                   capture_output=True, text=True)
    seed = tmp_path / "seed"
    seed.mkdir()
    _git(["init", "-b", "main"], str(seed))
    _git(["config", "user.email", "test@example.com"], str(seed))
    _git(["config", "user.name", "Test User"], str(seed))
    (seed / "a.txt").write_text("v1", encoding="utf-8")
    _git(["add", "-A"], str(seed))
    _git(["commit", "-m", "init"], str(seed))
    _git(["remote", "add", "origin", str(remote)], str(seed))
    assert _git(["push", "-u", "origin", "main"], str(seed)).returncode == 0

    monkeypatch.setattr("src.kernel.config.WORKSPACE_DIR", str(tmp_path / "ws"))
    monkeypatch.setattr(repogit, "clone_url_for", lambda repo_key: str(remote))
    wt = repogit.ensure_issue_worktree("gitcode:owner/repo", "coding", "5492")
    assert wt and os.path.isdir(wt)
    _git(["config", "user.email", "agent@example.com"], wt)
    _git(["config", "user.name", "Agent"], wt)
    return wt, remote


def _push_verify(remote, branch):
    return _git(["--git-dir", str(remote), "rev-parse", "--verify",
                 f"refs/heads/{branch}"], str(remote))


class TestReadonlySessionInjection:
    def test_readonly_env_prompt_and_single_attempt(self, remote_worktree, monkeypatch):
        wt, _remote = remote_worktree
        gitdir = repogit.resolve_gitdir(wt)
        _mock_readonly_prefix(monkeypatch, gitdir)

        calls = {"relocate": 0, "clone": 0}
        real_clone = repogit.create_task_private_clone

        def _count_relocate(*a, **kw):
            calls["relocate"] += 1
            return {"ok": False, "error": "simulated un-renamable read-only mount"}

        def _count_clone(*a, **kw):
            calls["clone"] += 1
            return real_clone(*a, **kw)

        monkeypatch.setattr(repogit, "_relocate_gitdir_to_session", _count_relocate)
        monkeypatch.setattr(repogit, "create_task_private_clone", _count_clone)

        env = {}
        prompt, status = repogit.inject_git_write_context(
            {"repo_key": "gitcode:owner/repo", "agent_type": "coding",
             "issue_id": "5492", "worktree_dir": wt}, env, "base")

        assert status["writable"] is False
        assert env["GRAPE_GIT_WRITABLE"] == "false"
        assert env["GRAPE_GIT_READONLY"] == "true"
        assert "READ-ONLY git session" in prompt
        assert "Do NOT retry git add/commit/fetch/push" in prompt
        assert "GRAPE_GIT_READONLY=true" in prompt
        assert calls == {"relocate": 1, "clone": 1}, calls

    def test_worker_and_direct_both_wire_injection(self):
        from src.domains.runtime.engine import agent, direct_executor

        for mod in (agent, direct_executor):
            _assert_inject_call_args(mod)


def _assigned_dict_keys(tree, var):
    keys = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if isinstance(target, ast.Name) and target.id == var:
                if isinstance(node.value, ast.Dict):
                    keys |= _dict_literal_keys(node.value)
            elif (isinstance(target, ast.Subscript)
                  and isinstance(target.value, ast.Name)
                  and target.value.id == var
                  and isinstance(target.slice, ast.Constant)
                  and isinstance(target.slice.value, str)):
                keys.add(target.slice.value)
    return keys


def _dict_literal_keys(node):
    keys = set()
    for key in node.keys:
        if isinstance(key, ast.Constant) and isinstance(key.value, str):
            keys.add(key.value)
    return keys


def _assert_inject_call_args(module):
    tree = ast.parse(inspect.getsource(module))
    calls = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and ((isinstance(node.func, ast.Name) and node.func.id == "inject_git_write_context")
             or getattr(node.func, "attr", "") == "inject_git_write_context")
    ]
    assert len(calls) == 1, (module.__name__, "需要且仅需一处注入调用")
    call = calls[0]
    assert len(call.args) == 3, (module.__name__, "注入调用应传 (task_view, env, prompt)")
    assert any(kw.arg == "token" for kw in call.keywords), module.__name__
    first = call.args[0]
    if isinstance(first, ast.Name):
        keys = _assigned_dict_keys(tree, first.id)
    elif isinstance(first, ast.Dict):
        keys = _dict_literal_keys(first)
    else:
        keys = set()
    assert "worktree_dir" in keys, (module.__name__, sorted(keys))


class TestWritableSessionChain:
    def test_relocated_session_add_commit_fetch_push_works(self, remote_worktree, monkeypatch):
        wt, remote = remote_worktree
        gitdir = repogit.resolve_gitdir(wt)
        _mock_readonly_prefix(monkeypatch, gitdir)
        env = {}
        _prompt, status = repogit.inject_git_write_context(
            {"repo_key": "gitcode:owner/repo", "agent_type": "coding",
             "issue_id": "5492", "worktree_dir": wt}, env, "base")
        assert status["writable"] is True, status
        assert status["mode"] == "relocated"
        assert env["GRAPE_GIT_WRITABLE"] == "true"
        assert "GRAPE_GIT_READONLY" not in env

        branch = _git(["rev-parse", "--abbrev-ref", "HEAD"], wt).stdout.strip()
        assert _git(["fetch", "origin"], wt).returncode == 0
        with open(os.path.join(wt, "m.txt"), "w", encoding="utf-8") as f:
            f.write("ok")
        assert _git(["add", "m.txt"], wt).returncode == 0
        assert _git(["commit", "-m", "issue5492 relocated"], wt).returncode == 0
        pushed = _git(["push", "origin", f"HEAD:refs/heads/{branch}"], wt)
        assert pushed.returncode == 0, pushed.stderr
        assert _push_verify(remote, branch).returncode == 0

    def test_delivery_clone_add_commit_push_to_real_remote(self, remote_worktree, monkeypatch):
        wt, remote = remote_worktree
        gitdir = repogit.resolve_gitdir(wt)
        _mock_readonly_prefix(monkeypatch, gitdir)
        monkeypatch.setattr(
            repogit, "_relocate_gitdir_to_session",
            lambda *a, **kw: {"ok": False, "error": "simulated un-renamable read-only mount"})
        env = {}
        prompt, status = repogit.inject_git_write_context(
            {"repo_key": "gitcode:owner/repo", "agent_type": "coding",
             "issue_id": "5492", "worktree_dir": wt}, env, "base")
        assert env["GRAPE_GIT_READONLY"] == "true"
        clone_dir = env.get(repogit.DELIVERY_CLONE_ENV)
        assert clone_dir and os.path.isdir(clone_dir), env
        assert "FALLBACK DELIVERY CLONE" in prompt
        origin = _git(["remote", "get-url", "origin"], clone_dir)
        assert origin.returncode == 0 and origin.stdout.strip() == str(remote)

        assert _git(["fetch", "origin"], clone_dir).returncode == 0
        with open(os.path.join(clone_dir, "deliver.txt"), "w", encoding="utf-8") as f:
            f.write("deliver")
        assert _git(["add", "deliver.txt"], clone_dir).returncode == 0
        assert _git(["commit", "-m", "issue5492 fallback"], clone_dir).returncode == 0
        branch = _git(["rev-parse", "--abbrev-ref", "HEAD"], clone_dir).stdout.strip()
        pushed = _git(["push", "origin", f"HEAD:refs/heads/{branch}"], clone_dir)
        assert pushed.returncode == 0, pushed.stderr
        assert _push_verify(remote, branch).returncode == 0
