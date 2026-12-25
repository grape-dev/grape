import os
import subprocess

import pytest

from src.domains.runtime.engine import cleanup, repogit

REPO = "gitcode:owner/repo"
ISSUE = "6118"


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


class _Fail:
    returncode = 1
    stdout = ""

    def __init__(self, stderr):
        self.stderr = stderr


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    src = _src_repo(tmp_path)
    monkeypatch.setattr("src.kernel.config.WORKSPACE_DIR", str(tmp_path / "ws"))
    monkeypatch.setattr(repogit, "clone_url_for", lambda repo_key: str(src))
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Test User")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "test@example.com")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "Test User")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "test@example.com")
    monkeypatch.setattr(
        repogit, "_inspector_delivery_probe",
        lambda repo_key, agent_type, issue_num, branch, delivery_branch="", token="":
        (f"feat/issue-{ISSUE}", False, True))
    wt = repogit.ensure_issue_worktree(REPO, "qa", ISSUE)
    assert wt and os.path.isdir(wt)
    return src, wt


def _checkout_conflict_runner(monkeypatch, conflict_stderr):
    real_run = repogit._run_git
    state = {"failed": False}

    def _is_baseline_checkout(args):
        if "checkout" not in args or "--detach" not in args:
            return False
        if any("origin/" in str(x) for x in args):
            return True
        return any(
            len(str(x)) == 40 and all(c in "0123456789abcdef" for c in str(x))
            for x in args)

    def _fake(args, *a, **k):
        if not state["failed"] and _is_baseline_checkout(args):
            state["failed"] = True
            return _Fail(conflict_stderr)
        return real_run(args, *a, **k)

    monkeypatch.setattr(repogit, "_run_git", _fake)
    return state


def _archive_dir():
    from src.kernel.repo_key import workspace_repo_dir
    return os.path.join(workspace_repo_dir(REPO), "artifacts")


def _ensure_pr_worktree(workspace, monkeypatch, pr_number):
    src, _wt0 = workspace
    sha = _git(["rev-parse", "HEAD"], str(src)).stdout.strip()
    monkeypatch.setattr(
        repogit, "resolve_pr_head_from_api",
        lambda *a, **k: {"sha": sha, "ref": f"feat/issue-{ISSUE}", "reason": ""})
    wt = repogit.ensure_issue_worktree(
        REPO, "qa", ISSUE, pr_number=str(pr_number), delivery_sha=sha)
    assert wt and os.path.isdir(wt)
    return wt


def test_is_checkout_would_overwrite():
    assert repogit._is_checkout_would_overwrite(
        "error: Your local changes to the following files would be "
        "overwritten by checkout:\n\tcontracts/openapi_baseline.json")
    assert repogit._is_checkout_would_overwrite(
        "error: The following untracked working tree files would be "
        "overwritten by checkout:")
    assert repogit._is_checkout_would_overwrite(
        "error: src/api/x.py: would be overwritten by checkout")
    assert not repogit._is_checkout_would_overwrite("fatal: bad revision 'HEAD'")
    assert not repogit._is_checkout_would_overwrite(
        "error: Your local changes would be overwritten by merge.")


def test_error_code_uppercase_family():
    for code in (repogit.WORKSPACE_REUSE_RACE,
                 repogit.WORKSPACE_REUSE_BUSY,
                 repogit.WORKSPACE_WORKTREE_REBUILD_FAILED):
        assert code == code.upper()
        assert code.startswith("WORKSPACE_")


def test_workspace_in_flight_excludes_current_task(monkeypatch, tmp_path):
    wt = tmp_path / "wt"
    wt.mkdir()
    monkeypatch.setattr(repogit, "_read_workspace_lease", lambda d: {
        "task_id": "other", "expires_at": 0})
    monkeypatch.setattr(
        "src.domains.runtime.engine.cleanup._active_issue_sibling_tasks",
        lambda *a, **k: {"sibling"})
    assert repogit.workspace_in_flight(str(wt), REPO, ISSUE, "qa",
                                       exclude_task_id="self") is True
    monkeypatch.setattr(
        "src.domains.runtime.engine.cleanup._active_issue_sibling_tasks",
        lambda *a, **k: set())
    assert repogit.workspace_in_flight(str(wt), REPO, ISSUE, "qa",
                                       exclude_task_id="self") is False
    monkeypatch.setattr(
        "src.domains.runtime.engine.cleanup._active_issue_sibling_tasks",
        lambda *a, **k: None)
    assert repogit.workspace_in_flight(str(wt), REPO, ISSUE, "qa",
                                       exclude_task_id="self") is True


def test_reuse_refuses_shared_worktree_when_lease_live(workspace, monkeypatch):
    _src, wt = workspace
    touched = {"tracking_ref": 0}

    def _spy_tracking_ref(*a, **k):
        touched["tracking_ref"] += 1
        return ""

    monkeypatch.setattr(repogit, "_ensure_baseline_tracking_ref", _spy_tracking_ref)
    monkeypatch.setattr(repogit, "workspace_lease_live", lambda d, now=None: True)
    head_before = _git(["rev-parse", "HEAD"], wt).stdout.strip()

    wt2 = repogit.ensure_issue_worktree(REPO, "qa", ISSUE)

    assert wt2 is None
    assert touched["tracking_ref"] == 0
    assert os.path.isdir(wt)
    assert _git(["rev-parse", "HEAD"], wt).stdout.strip() == head_before
    refused = repogit.degrade_refused(REPO, ISSUE, "qa")
    assert refused.get("code") == repogit.WORKSPACE_REUSE_BUSY


def test_reuse_refuses_shared_worktree_when_sibling_task_in_flight(workspace,
                                                                   monkeypatch):
    _src, wt = workspace
    touched = {"tracking_ref": 0, "checkout": 0}

    monkeypatch.setattr(repogit, "_read_workspace_lease", lambda d: {})
    monkeypatch.setattr(
        "src.domains.runtime.engine.cleanup._active_issue_sibling_tasks",
        lambda *a, **k: {"sibling-task"})

    def _spy_tracking_ref(*a, **k):
        touched["tracking_ref"] += 1
        return ""

    real_run = repogit._run_git

    def _run(args, *a, **k):
        if "checkout" in args and "--detach" in args:
            touched["checkout"] += 1
        return real_run(args, *a, **k)

    monkeypatch.setattr(repogit, "_ensure_baseline_tracking_ref", _spy_tracking_ref)
    monkeypatch.setattr(repogit, "_run_git", _run)
    head_before = _git(["rev-parse", "HEAD"], wt).stdout.strip()

    wt2 = repogit.ensure_issue_worktree(REPO, "qa", ISSUE, task_id="self-task")

    assert wt2 is None
    assert touched["tracking_ref"] == 0 and touched["checkout"] == 0
    assert os.path.isdir(wt)
    assert _git(["rev-parse", "HEAD"], wt).stdout.strip() == head_before
    refused = repogit.degrade_refused(REPO, ISSUE, "qa")
    assert refused.get("code") == repogit.WORKSPACE_REUSE_BUSY


def test_reuse_checks_out_when_no_sibling_task(workspace, monkeypatch):
    _src, wt = workspace
    touched = {"checkout": 0}
    monkeypatch.setattr(repogit, "_read_workspace_lease", lambda d: {})
    monkeypatch.setattr(
        "src.domains.runtime.engine.cleanup._active_issue_sibling_tasks",
        lambda *a, **k: set())
    real_run = repogit._run_git

    def _run(args, *a, **k):
        if "checkout" in args and "--detach" in args:
            touched["checkout"] += 1
        return real_run(args, *a, **k)

    monkeypatch.setattr(repogit, "_run_git", _run)
    _git(["checkout", "--detach", "HEAD"], wt)
    with open(os.path.join(wt, "stale.txt"), "w", encoding="utf-8") as f:
        f.write("stale")
    _git(["add", "stale.txt"], wt)
    _git(["commit", "-m", "stale local commit"], wt)
    head_expected = _git(["rev-parse", "HEAD"], wt).stdout.strip()

    wt2 = repogit.ensure_issue_worktree(REPO, "qa", ISSUE, task_id="self-task")

    assert wt2 == wt
    assert touched["checkout"] == 1
    head_now = _git(["rev-parse", "HEAD"], wt).stdout.strip()
    base_sha = _git(["rev-parse", "origin/main"], wt).stdout.strip()
    assert head_now == base_sha and head_now != head_expected


def test_reuse_checkout_race_fails_closed(workspace, monkeypatch):
    _src, wt = workspace
    calls = {"lease": 0}

    def _lease(d, now=None):
        calls["lease"] += 1
        return calls["lease"] >= 2

    monkeypatch.setattr(repogit, "workspace_lease_live", _lease)
    monkeypatch.setattr(
        repogit, "_rebuild_reused_worktree_after_checkout_conflict",
        lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("race 场景不得存档重建（会破坏在飞任务）")))
    _checkout_conflict_runner(monkeypatch,
                              "error: x.py: would be overwritten by checkout")

    result = repogit.ensure_issue_worktree(REPO, "qa", ISSUE)

    assert result is None
    refused = repogit.degrade_refused(REPO, ISSUE, "qa")
    assert refused.get("code") == repogit.WORKSPACE_REUSE_RACE
    assert os.path.isdir(wt)


def test_reuse_checkout_conflict_archives_and_rebuilds(workspace, monkeypatch):
    _src, wt = workspace
    monkeypatch.setattr(repogit, "workspace_lease_live", lambda d, now=None: False)
    _checkout_conflict_runner(monkeypatch,
                              "error: x.py: would be overwritten by checkout")

    result = repogit.ensure_issue_worktree(REPO, "qa", ISSUE)

    assert result == wt and os.path.isdir(wt)
    assert os.path.isdir(_archive_dir())
    assert any(name.startswith("workspace-") and "-reuse-checkout-conflict" in name
               for name in os.listdir(_archive_dir()))
    porcelain = _git(["status", "--porcelain"], wt)
    assert porcelain.returncode == 0 and porcelain.stdout.strip() == ""


def test_rebuild_helper_archives_dirty_tree_and_recreates(workspace):
    _src, wt = workspace
    with open(os.path.join(wt, "dirty.txt"), "w", encoding="utf-8") as f:
        f.write("keep me")
    base = repogit.repo_base_dir(REPO)

    out = repogit._rebuild_reused_worktree_after_checkout_conflict(
        REPO, wt, base, f"feat/issue-{ISSUE}", "main", ISSUE, "qa", token="")

    assert out.get("ok") is True, out
    assert os.path.isdir(wt)
    assert _git(["status", "--porcelain"], wt).stdout.strip() == ""
    patches = [name for name in os.listdir(_archive_dir())
               if name.endswith("-reuse-checkout-conflict.patch")]
    assert patches
    with open(os.path.join(_archive_dir(), patches[0]), encoding="utf-8") as f:
        archived = f.read()
    assert "keep me" in archived
    assert "dirty.txt" in archived


def test_second_dirty_recheck_fails_closed_as_race(workspace, monkeypatch):
    _src, wt = workspace
    monkeypatch.setattr(repogit, "workspace_lease_live", lambda d, now=None: False)
    real_state = repogit._worktree_state
    calls = {"n": 0}

    def _state(path, token=""):
        calls["n"] += 1
        if calls["n"] >= 2:
            return 1, "HEAD", "deadbeef"
        return real_state(path, token=token)

    monkeypatch.setattr(repogit, "_worktree_state", _state)
    monkeypatch.setattr(
        repogit, "_rebuild_reused_worktree_after_checkout_conflict",
        lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("二次 dirty 复核命中不得重建（可能在飞）")))

    result = repogit.ensure_issue_worktree(REPO, "qa", ISSUE)

    assert result is None
    assert os.path.isdir(wt)
    refused = repogit.degrade_refused(REPO, ISSUE, "qa")
    assert refused.get("code") == repogit.WORKSPACE_REUSE_RACE


def test_rebuild_failure_uses_dedicated_error_code(workspace, monkeypatch):
    _src, wt = workspace
    monkeypatch.setattr(repogit, "workspace_lease_live", lambda d, now=None: False)
    monkeypatch.setattr(
        repogit, "_rebuild_reused_worktree_after_checkout_conflict",
        lambda *a, **k: {"ok": False, "reason": "remove_failed"})
    _checkout_conflict_runner(monkeypatch,
                              "error: x.py: would be overwritten by checkout")

    result = repogit.ensure_issue_worktree(REPO, "qa", ISSUE)

    assert result is None
    assert os.path.isdir(wt)
    refused = repogit.degrade_refused(REPO, ISSUE, "qa")
    assert refused.get("code") == repogit.WORKSPACE_WORKTREE_REBUILD_FAILED
    failure = repogit.worktree_last_failure(REPO, ISSUE, "qa")
    assert failure.get("error_code") == repogit.WORKSPACE_WORKTREE_REBUILD_FAILED


def test_same_issue_two_pr_worktrees_isolated(workspace, monkeypatch):
    _src, wt0 = workspace
    _sha = _git(["rev-parse", "HEAD"], str(_src)).stdout.strip()
    monkeypatch.setattr(repogit, "workspace_lease_live", lambda d, now=None: False)
    monkeypatch.setattr(repogit, "resolve_pr_head_from_api",
                        lambda *a, **k: {"sha": _sha, "ref": "feat/issue-6118",
                                         "reason": ""})

    wt1 = repogit.ensure_issue_worktree(
        REPO, "qa", ISSUE, pr_number="3086", delivery_sha=_sha)
    wt2 = repogit.ensure_issue_worktree(
        REPO, "qa", ISSUE, pr_number="3087", delivery_sha=_sha)

    assert wt1 and wt2
    assert wt1 != wt2 and wt1 != wt0 and wt2 != wt0
    assert os.path.isdir(wt1) and os.path.isdir(wt2)
    for wt in (wt1, wt2):
        porcelain = _git(["status", "--porcelain"], wt)
        assert porcelain.returncode == 0 and porcelain.stdout.strip() == ""


def test_active_issue_sibling_tasks_scopes_by_issue_and_pr(monkeypatch):
    rows = [
        ("sib-same-pr", REPO, "qa", f"#{ISSUE}::pr3086"),
        ("sib-other-pr", REPO, "qa", f"#{ISSUE}::pr3087"),
        ("sib-no-pr", REPO, "qa", f"#{ISSUE}"),
        ("sib-other-issue", REPO, "qa", "#9999::pr3086"),
    ]
    monkeypatch.setattr(
        cleanup, "_query_active_issue_sessions", lambda *a, **k: rows)

    same = cleanup._active_issue_sibling_tasks(
        REPO, "qa", ISSUE, "self-task", pr_number="3086")
    assert same == {"sib-same-pr"}
    assert cleanup._active_issue_sibling_tasks(
        REPO, "qa", ISSUE, "self-task", pr_number="3087") == {"sib-other-pr"}
    assert cleanup._active_issue_sibling_tasks(
        REPO, "qa", ISSUE, "self-task") == {"sib-no-pr"}


def test_reuse_same_pr_sibling_in_flight_is_busy(workspace, monkeypatch):
    wt = _ensure_pr_worktree(workspace, monkeypatch, "3086")
    monkeypatch.setattr(
        cleanup, "_query_active_issue_sessions",
        lambda *a, **k: [
            ("sib-same-pr", REPO, "qa", f"#{ISSUE}::pr3086")])
    head_before = _git(["rev-parse", "HEAD"], wt).stdout.strip()

    result = repogit.ensure_issue_worktree(
        REPO, "qa", ISSUE, task_id="self-task", pr_number="3086")

    assert result is None
    assert os.path.isdir(wt)
    assert _git(["rev-parse", "HEAD"], wt).stdout.strip() == head_before
    refused = repogit.degrade_refused(REPO, ISSUE, "qa")
    assert refused.get("code") == repogit.WORKSPACE_REUSE_BUSY


def test_reuse_other_pr_sibling_does_not_block(workspace, monkeypatch):
    wt = _ensure_pr_worktree(workspace, monkeypatch, "3086")
    monkeypatch.setattr(
        cleanup, "_query_active_issue_sessions",
        lambda *a, **k: [
            ("sib-other-pr", REPO, "qa", f"#{ISSUE}::pr3087")])
    touched = {"checkout": 0}
    real_run = repogit._run_git

    def _run(args, *a, **k):
        if "checkout" in args and "--detach" in args:
            touched["checkout"] += 1
        return real_run(args, *a, **k)

    monkeypatch.setattr(repogit, "_run_git", _run)

    result = repogit.ensure_issue_worktree(
        REPO, "qa", ISSUE, task_id="self-task", pr_number="3086")

    assert result == wt
    assert touched["checkout"] == 1
    refused = repogit.degrade_refused(REPO, ISSUE, "qa")
    assert refused.get("code") != repogit.WORKSPACE_REUSE_BUSY


def test_normal_reuse_does_not_rebuild(workspace, monkeypatch):
    _src, wt = workspace
    monkeypatch.setattr(repogit, "workspace_lease_live", lambda d, now=None: False)
    monkeypatch.setattr(
        repogit, "_rebuild_reused_worktree_after_checkout_conflict",
        lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("正常复用不得触发存档重建")))

    assert repogit.ensure_issue_worktree(REPO, "qa", ISSUE) == wt
