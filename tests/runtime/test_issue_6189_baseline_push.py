from __future__ import annotations

import os
import subprocess

import pytest

from src.domains.runtime.engine import branch_guard as bg
from src.domains.runtime.engine import repogit

REPO = "gitcode:issue6189/test"
BRANCH = "feat/issue-6189"


class _R:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _git(args, cwd):
    return subprocess.run(["git", "-C", cwd] + args, capture_output=True, text=True)


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    repogit.clear_baseline_push_cache()
    monkeypatch.setattr("src.kernel.config.WORKSPACE_DIR", str(tmp_path / "ws"))
    base = tmp_path / "base.git"
    _git(["init", "--bare", str(base)], str(tmp_path))
    monkeypatch.setattr(repogit, "repo_base_dir", lambda repo_key: str(base))
    yield
    repogit.clear_baseline_push_cache()


def _fake_run_git(remote_heads, push_result=None, baseline_sha="base-sha"):
    calls = []

    def _run(args, **kw):
        calls.append(list(args))
        if "ls-remote" in args:
            out = "".join(f"{'0' * 40}\trefs/heads/{h}\n" for h in remote_heads)
            return _R(0, out)
        if "rev-parse" in args:
            if any("origin/main" in a or "refs/heads/main" in a for a in args):
                return _R(0, f"{baseline_sha}\n")
            return _R(0, "local-sha\n")
        if "push" in args:
            return push_result or _R(0, "")
        return _R(0, "")

    return _run, calls


def _push_calls(calls):
    return [c for c in calls if "push" in c]


def _patch_guard(monkeypatch):
    monkeypatch.setattr(bg, "preflight_push", lambda *a, **k: {"allowed": True})
    monkeypatch.setattr(repogit, "_resolve_base_branch",
                        lambda *a, **k: ("main", "", ""))


def test_first_delivery_pushes_baseline_then_branch(monkeypatch):
    _patch_guard(monkeypatch)
    run_git, calls = _fake_run_git(["feat/issue-6189"])

    got = bg.guarded_push(REPO, BRANCH, "/tmp", token="t", run_git=run_git)

    assert got["ok"] is True
    pushes = _push_calls(calls)
    assert len(pushes) == 1, pushes
    argv = pushes[0]
    assert "--atomic" in argv, argv
    i_base = argv.index("base-sha:refs/heads/main")
    i_head = argv.index("HEAD:refs/heads/feat/issue-6189")
    assert i_base < i_head, "基线 refspec 必须先于特性分支"


def test_baseline_present_skips_push_and_caches_probe(monkeypatch):
    _patch_guard(monkeypatch)
    run_git, calls = _fake_run_git(["feat/issue-6189", "main"])

    first = bg.guarded_push(REPO, BRANCH, "/tmp", token="t", run_git=run_git)
    second = bg.guarded_push(REPO, BRANCH, "/tmp", token="t", run_git=run_git)

    assert first["ok"] and second["ok"]
    for argv in _push_calls(calls):
        assert not any("refs/heads/main" in a for a in argv), argv
    ls_remote = [c for c in calls if "ls-remote" in c]
    assert len(ls_remote) == 1, "同一次交付内应缓存幂等探测结果"


def test_non_feat_remote_heads_are_left_untouched(monkeypatch):
    _patch_guard(monkeypatch)
    monkeypatch.setattr(repogit, "_origin_head_branch", lambda *a, **k: "develop")
    run_git, calls = _fake_run_git(["feat/issue-6189", "develop"])

    got = bg.guarded_push(REPO, BRANCH, "/tmp", token="t", run_git=run_git)

    assert got["ok"] is True
    assert len(_push_calls(calls)) == 1
    assert not any("refs/heads/main" in a for a in _push_calls(calls)[0])


def test_non_baseline_only_remote_heads_trigger_backfill(monkeypatch):
    _patch_guard(monkeypatch)
    run_git, calls = _fake_run_git(["feat/issue-6189", "fix/hotfix"])

    got = bg.guarded_push(REPO, BRANCH, "/tmp", token="t", run_git=run_git)

    assert got["ok"] is True
    argv = _push_calls(calls)[0]
    assert any("refs/heads/main" in a for a in argv), argv


def test_baseline_resolve_failure_is_explicit(monkeypatch):
    _patch_guard(monkeypatch)

    def _boom(*a, **k):
        raise repogit.WorkspaceBaselineUnavailableError(
            "/tmp/base", requested="main", candidates=("main", "master"))

    monkeypatch.setattr(repogit, "_resolve_base_branch", _boom)
    run_git, calls = _fake_run_git(["feat/issue-6189"])

    got = bg.guarded_push(REPO, BRANCH, "/tmp", token="t", run_git=run_git)

    assert got["ok"] is False, got
    assert got["reason"] == "baseline_unavailable", got
    assert not _push_calls(calls), "解析失败时不得退化只推特性分支"


def test_baseline_push_failure_is_explicit(monkeypatch):
    _patch_guard(monkeypatch)
    run_git, _calls = _fake_run_git(
        ["feat/issue-6189"], push_result=_R(1, "", "boom"))

    got = bg.guarded_push(REPO, BRANCH, "/tmp", token="t", run_git=run_git)

    assert got["ok"] is False
    assert got["reason"] == "baseline_push_failed"
    assert "baseline_push_failed" in got["message"]


def test_atomic_unsupported_falls_back_to_sequential(monkeypatch):
    _patch_guard(monkeypatch)
    state = {"n": 0}

    def _run(args, **kw):
        if "ls-remote" in args:
            return _R(0, "0" * 40 + "\trefs/heads/feat/issue-6189\n")
        if "rev-parse" in args:
            return _R(0, "local-sha\n")
        if "push" in args:
            state["n"] += 1
            if "--atomic" in args:
                return _R(1, "", "the receiving end does not support --atomic push")
            return _R(0, "")
        return _R(0, "")

    got = bg.guarded_push(REPO, BRANCH, "/tmp", token="t", run_git=_run)

    assert got["ok"] is True
    assert state["n"] == 3, "atomic 失败 → 基线、特性分支顺序各推一次"


def test_ensure_delivery_baseline_pushes_baseline_only(monkeypatch):
    monkeypatch.setattr(repogit, "_resolve_base_branch",
                        lambda *a, **k: ("main", "", ""))
    run_git, calls = _fake_run_git(["feat/issue-6189"])

    got = repogit.ensure_delivery_baseline(
        REPO, "/tmp", head_branch=BRANCH, run_git=run_git)

    assert got["ok"] is True and got["needed"] is True, got
    assert got["baseline"] == "main", got
    pushes = _push_calls(calls)
    assert len(pushes) == 1, pushes
    assert "--no-verify" in pushes[0], pushes[0]
    assert any("refs/heads/main" in a for a in pushes[0]), pushes[0]
    assert not any("refs/heads/feat/issue-6189" in a for a in pushes[0]), pushes[0]


def test_ensure_delivery_baseline_resolve_failure_is_explicit(monkeypatch):
    def _boom(*a, **k):
        raise repogit.WorkspaceBaselineUnavailableError(
            "/tmp/base", requested="main", candidates=("main", "master"))

    monkeypatch.setattr(repogit, "_resolve_base_branch", _boom)
    run_git, calls = _fake_run_git(["feat/issue-6189"])

    got = repogit.ensure_delivery_baseline(
        REPO, "/tmp", head_branch=BRANCH, run_git=run_git)

    assert got["ok"] is False and got["needed"] is True, got
    assert got["reason"] == "baseline_unavailable", got
    assert not _push_calls(calls), "解析失败时不得退化只推特性分支"


def _init_src(tmp_path, name="src"):
    src = tmp_path / name
    src.mkdir()
    _git(["init", "-b", "main"], str(src))
    _git(["config", "user.email", "test@example.com"], str(src))
    _git(["config", "user.name", "Test User"], str(src))
    (src / "a.txt").write_text("v1", encoding="utf-8")
    _git(["add", "-A"], str(src))
    _git(["commit", "-m", "init"], str(src))
    return src


def test_second_task_builds_from_pushed_baseline(tmp_path, monkeypatch):
    remote = tmp_path / "remote.git"
    _git(["init", "--bare", str(remote)], str(tmp_path))
    src = _init_src(tmp_path)
    _git(["remote", "add", "origin", str(remote)], str(src))
    _git(["push", "origin", "main"], str(src))

    _git(["checkout", "-b", "feat/issue-6189"], str(src))
    (src / "b.txt").write_text("v2", encoding="utf-8")
    _git(["add", "-A"], str(src))
    _git(["commit", "-m", "feature"], str(src))
    _git(["push", "origin", "feat/issue-6189"], str(src))
    _git(["update-ref", "-d", "refs/heads/main"], str(remote))

    repogit.clear_baseline_push_cache()
    monkeypatch.setattr(repogit, "repo_base_dir", lambda repo_key: str(src))
    monkeypatch.setattr(repogit, "clone_url_for", lambda repo_key: str(remote))

    got = repogit.push_branch_with_baseline(
        REPO, str(src), "feat/issue-6189", token="")
    assert got["ok"] is True, got
    assert got["baseline"] == "main", got

    heads = _git(["for-each-ref", "--format=%(refname:short)", "refs/heads"],
                 str(remote)).stdout.split()
    assert "main" in heads and "feat/issue-6189" in heads, heads

    mirror = tmp_path / "mirror.git"
    _git(["init", "--bare", str(mirror)], str(tmp_path))
    _git(["fetch", str(remote), "+refs/heads/*:refs/remotes/origin/*"], str(mirror))
    resolved = repogit._default_base_branch(str(mirror), token="", repo_key="")
    assert resolved == "main", resolved

def test_pre_push_hook_backfills_baseline_via_real_entry(tmp_path, monkeypatch):
    import io as _io

    remote = tmp_path / "remote.git"
    _git(["init", "--bare", str(remote)], str(tmp_path))
    wt = tmp_path / "wt"
    wt.mkdir()
    _git(["init", "-b", "main"], str(wt))
    _git(["config", "user.email", "t@e.com"], str(wt))
    _git(["config", "user.name", "T"], str(wt))
    (wt / "a.txt").write_text("a", encoding="utf-8")
    _git(["add", "-A"], str(wt))
    _git(["commit", "-m", "init"], str(wt))
    main_sha = _git(["rev-parse", "HEAD"], str(wt)).stdout.strip()
    _git(["remote", "add", "origin", str(remote)], str(wt))
    _git(["update-ref", "refs/remotes/origin/main", main_sha], str(wt))
    _git(["checkout", "-b", "feat/issue-6189"], str(wt))
    (wt / "b.txt").write_text("b", encoding="utf-8")
    _git(["add", "-A"], str(wt))
    _git(["commit", "-m", "feature"], str(wt))
    feat_sha = _git(["rev-parse", "HEAD"], str(wt)).stdout.strip()

    repogit.clear_baseline_push_cache()
    monkeypatch.setattr(repogit, "repo_base_dir", lambda repo_key: str(wt / ".git"))
    monkeypatch.setattr(bg, "acquire_branch_lease", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(bg, "release_branch_lease", lambda *a, **k: None)
    monkeypatch.setattr(bg, "_fetch_pr_state_via_grape",
                        lambda *a, **k: {"state": "open"})
    monkeypatch.setattr(bg, "check_workflow_scope_push",
                        lambda *a, **k: {"allowed": True})
    monkeypatch.chdir(wt)

    stdin = (f"refs/heads/feat/issue-6189 {feat_sha} "
             f"refs/heads/feat/issue-6189 {'0' * 40}\n")
    monkeypatch.setattr(bg.sys, "stdin", _io.StringIO(stdin))

    assert bg.hook_main([REPO, ""]) == 0

    heads = _git(["for-each-ref", "--format=%(refname:short)", "refs/heads"],
                 str(remote)).stdout.split()
    assert "main" in heads, heads

    _git(["push", "origin", "feat/issue-6189"], str(wt))
    heads = _git(["for-each-ref", "--format=%(refname:short)", "refs/heads"],
                 str(remote)).stdout.split()
    assert "main" in heads and "feat/issue-6189" in heads, heads
