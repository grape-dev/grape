from __future__ import annotations

import os
import subprocess

import pytest

from src.domains.runtime.engine import repogit

RK = "gitcode:owner/repo"
ISSUE = "6096"


def _git(args, cwd):
    return subprocess.run(["git", "-C", cwd] + args, capture_output=True, text=True)


def _commit(src, name, content):
    (src / name).write_text(content, encoding="utf-8")
    assert _git(["add", name], str(src)).returncode == 0
    r = _git(["commit", "-m", f"add {name}"], str(src))
    assert r.returncode == 0, r.stderr
    return _git(["rev-parse", "HEAD"], str(src)).stdout.strip()


def _proc(returncode, stderr=""):
    return subprocess.CompletedProcess(args=[], returncode=returncode,
                                       stdout="", stderr=stderr)


@pytest.fixture
def src_repo(tmp_path, monkeypatch):
    src = tmp_path / "src"
    src.mkdir()
    assert _git(["init", "-b", "main"], str(src)).returncode == 0
    _git(["config", "user.email", "test@example.com"], str(src))
    _git(["config", "user.name", "Test User"], str(src))
    (src / "a.txt").write_text("v1\n", encoding="utf-8")
    _git(["add", "-A"], str(src))
    assert _git(["commit", "-m", "init"], str(src)).returncode == 0
    monkeypatch.setattr("src.kernel.config.WORKSPACE_DIR", str(tmp_path / "ws"))
    monkeypatch.setattr(repogit, "clone_url_for", lambda repo_key: str(src))
    repogit.clear_worktree_failure()
    yield src
    repogit.clear_worktree_failure()


def _head(wt):
    return repogit.worktree_head_sha(wt)


def _fail_avail_result(reason="fatal: couldn't find remote ref refs/pull/706/head"):
    return {"ok": False, "readonly": False, "reason": reason,
            "attempts": [], "fetched": ""}




def test_retry_non_network_opt_in_retries_missing_ref_then_success(monkeypatch):
    monkeypatch.setattr(repogit, "_run_git", lambda *a, **k: _proc(0))
    calls = {"n": 0}

    def _flaky(*a, **k):
        calls["n"] += 1
        if calls["n"] < 3:
            return _proc(128, "fatal: couldn't find remote ref refs/pull/706/head")
        return _proc(0)

    monkeypatch.setattr(repogit, "_run_git", _flaky)
    r = repogit._run_git_retry(["fetch"], token="t", retries=3, base_delay=0,
                               retry_non_network=True)
    assert r.returncode == 0
    assert calls["n"] == 3


def test_retry_non_network_bounded_returns_last(monkeypatch):
    calls = {"n": 0}

    def _always_fail(*a, **k):
        calls["n"] += 1
        return _proc(128, "fatal: couldn't find remote ref refs/pull/706/head")

    monkeypatch.setattr(repogit, "_run_git", _always_fail)
    r = repogit._run_git_retry(["fetch"], token="t", retries=2, base_delay=0,
                               retry_non_network=True)
    assert r.returncode == 128
    assert calls["n"] == 2


def test_default_retry_still_fast_fails_non_network(monkeypatch):
    calls = {"n": 0}

    def _fail(*a, **k):
        calls["n"] += 1
        return _proc(128, "fatal: couldn't find remote ref refs/pull/706/head")

    monkeypatch.setattr(repogit, "_run_git", _fail)
    r = repogit._run_git_retry(["fetch"], token="t", retries=3, base_delay=0)
    assert r.returncode == 128
    assert calls["n"] == 1




def test_unrefreshable_triggers_reset_and_recovers(src_repo, monkeypatch):
    init_sha = _git(["rev-parse", "HEAD"], str(src_repo)).stdout.strip()
    real_avail = repogit.ensure_delivery_commit
    avail_calls = {"n": 0}
    resets = []
    real_cleanup = repogit.cleanup_issue_worktree

    def _flaky_avail(base, sha, **kw):
        avail_calls["n"] += 1
        if avail_calls["n"] == 1:
            return _fail_avail_result()
        return real_avail(base, sha, **kw)

    def _spy_cleanup(*a, **k):
        resets.append(k)
        return real_cleanup(*a, **k)

    monkeypatch.setattr(repogit, "ensure_delivery_commit", _flaky_avail)
    monkeypatch.setattr(repogit, "cleanup_issue_worktree", _spy_cleanup)

    wt = repogit.ensure_issue_worktree(
        RK, "qa", ISSUE, delivery_sha=init_sha, delivery_ref="main")

    assert wt
    assert _head(wt) == init_sha
    assert avail_calls["n"] == 2, "首次失败后必须重试一次"
    assert len(resets) == 1, "重试前必须执行一次 workspace reset 同源动作"
    assert resets[0].get("reason") == "delivery_head_unrefreshable"
    assert resets[0].get("pr_number") == ""


def _insert_running_task(task_id, cwd, issue_session_id):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR IGNORE INTO issue_agent_session"
            " (id, repo_key, agent_type, issue_id) VALUES (?,?,?,?)",
            (issue_session_id, RK, "qa", ISSUE))
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, prompt,"
            " repo_key, agent_type, issue_session_id, status, cwd)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (task_id, "s-" + task_id, 1, "p", RK, "qa",
             issue_session_id, "running", cwd))
        db.commit()


def _drop_task_rows(task_ids, session_ids=()):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        for tid in task_ids:
            c.execute("DELETE FROM agent_tasks WHERE id=?", (tid,))
        for sid in session_ids:
            c.execute("DELETE FROM issue_agent_session WHERE id=?", (sid,))
        db.commit()


def test_unrefreshable_reset_allows_current_running_task_row(src_repo, monkeypatch):
    init_sha = _git(["rev-parse", "HEAD"], str(src_repo)).stdout.strip()
    real_avail = repogit.ensure_delivery_commit
    avail_calls = {"n": 0}

    def _flaky_avail(base, sha, **kw):
        avail_calls["n"] += 1
        if avail_calls["n"] == 1:
            return _fail_avail_result()
        return real_avail(base, sha, **kw)

    monkeypatch.setattr(repogit, "ensure_delivery_commit", _flaky_avail)
    issue_dir = repogit.issue_dir_for(RK, "qa", ISSUE)
    _insert_running_task("t-6096-self", issue_dir, ISSUE)
    try:
        wt = repogit.ensure_issue_worktree(
            RK, "qa", ISSUE, delivery_sha=init_sha, delivery_ref="main",
            task_id="t-6096-self")
        assert wt and os.path.isdir(wt)
        assert _head(wt) == init_sha
        assert avail_calls["n"] == 2, "自身 running 行不得阻止自动 reset 后重试"
    finally:
        _drop_task_rows(["t-6096-self"], [ISSUE])


def test_unrefreshable_reset_refused_stays_fail_closed(src_repo, monkeypatch):
    init_sha = _git(["rev-parse", "HEAD"], str(src_repo)).stdout.strip()
    avail_calls = {"n": 0}

    def _fail_avail(*a, **k):
        avail_calls["n"] += 1
        return _fail_avail_result()

    monkeypatch.setattr(repogit, "ensure_delivery_commit", _fail_avail)
    monkeypatch.setattr(repogit, "cleanup_issue_worktree", lambda *a, **k: False)

    with pytest.raises(repogit.WorkspaceBaselineError) as ei:
        repogit.ensure_issue_worktree(
            RK, "qa", ISSUE, delivery_sha=init_sha, delivery_ref="main")

    assert ei.value.reason == "delivery_head_unrefreshable"
    assert ei.value.to_dict()["recovery_endpoint"] == "/api/issues/{issue_id}/workspace/reset"
    assert avail_calls["n"] == 1, "reset 未成功时不应继续重试"


def test_unrefreshable_reset_succeeds_but_refetch_fails_bounded(src_repo, monkeypatch):
    init_sha = _git(["rev-parse", "HEAD"], str(src_repo)).stdout.strip()
    avail_calls = {"n": 0}
    resets = []
    real_cleanup = repogit.cleanup_issue_worktree

    def _always_fail(*a, **k):
        avail_calls["n"] += 1
        return _fail_avail_result()

    def _spy_cleanup(*a, **k):
        resets.append(k)
        return real_cleanup(*a, **k)

    monkeypatch.setattr(repogit, "ensure_delivery_commit", _always_fail)
    monkeypatch.setattr(repogit, "cleanup_issue_worktree", _spy_cleanup)

    with pytest.raises(repogit.WorkspaceBaselineError) as ei:
        repogit.ensure_issue_worktree(
            RK, "qa", ISSUE, delivery_sha=init_sha, delivery_ref="main")

    assert ei.value.reason == "delivery_head_unrefreshable"
    assert ei.value.to_dict()["recovery_endpoint"]
    assert avail_calls["n"] == 2, "最多自动恢复一次"
    assert len(resets) == 1, "重试不能反复触发 reset"


def test_non_unrefreshable_baseline_error_does_not_reset(src_repo, monkeypatch):
    resets = []

    def _raise_other(*a, **k):
        raise repogit.WorkspaceBaselineError(
            ISSUE, "p", "expected", "actual", 1, 2, reason="diverged")

    monkeypatch.setattr(repogit, "_ensure_issue_worktree_impl", _raise_other)
    monkeypatch.setattr(repogit, "cleanup_issue_worktree",
                        lambda *a, **k: resets.append(k) or True)

    with pytest.raises(repogit.WorkspaceBaselineError) as ei:
        repogit.ensure_issue_worktree(RK, "qa", ISSUE)
    assert ei.value.reason == "diverged"
    assert resets == []
