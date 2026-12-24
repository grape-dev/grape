"""Issue #6508：task_terminal 重置前的活跃 successor 会话守卫。

终态清理删除 `issues/<n>/pr-<m>/<agent>` 前，若同工位仍有在飞 successor 会话（或其
子进程/租约），保留现场并把推迟事实落记录；占用者终态清理或巡检 TTL 执行重置后清除。

覆盖验收：
- 活跃 successor 会话存在 → 不删除工作树、脏文件保持可用、推迟记录可追溯；
- 无活跃会话 → 证据存档后删除，不残留推迟记录；
- 推迟后的重置在 successor 终态（不再活跃）时自动执行并清掉记录；
- 仅当前任务子进程存活时，推迟记录标注实际触发口径而非虚构 successor；
- DB 探测失败 fail-closed（宁保留，不误删）；
- 巡检 TTL 删除工作树后清掉推迟记录，并按 PR 工位隔离。
"""
import json
import os
import subprocess
import time

import pytest

from src.domains.runtime.engine import cleanup, repogit
from src.domains.runtime.engine import worktree_guard as wg
from src.kernel.repo_key import workspace_repo_dir

REPO = "gitcode:owner/repo"


def _git(args, cwd):
    return subprocess.run(["git", "-C", cwd] + args, capture_output=True, text=True)


@pytest.fixture
def git_src(tmp_path):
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
def repo(git_src, tmp_path, monkeypatch):
    monkeypatch.setattr("src.kernel.config.WORKSPACE_DIR", str(tmp_path / "ws"))
    monkeypatch.setattr(repogit, "clone_url_for", lambda repo_key: str(git_src))
    monkeypatch.setattr(repogit, "_active_workspace_sessions", lambda: set())
    return REPO


def _wt(repo, num="6508", pr_number=""):
    wt = repogit.ensure_issue_worktree(repo, "coding", num, pr_number=pr_number)
    assert wt and os.path.isdir(wt)
    _git(["config", "user.email", "test@example.com"], wt)
    _git(["config", "user.name", "Test User"], wt)
    return wt


def _touch_dirty(wt, text="uncommitted successor work"):
    with open(os.path.join(wt, "wip.txt"), "w", encoding="utf-8") as f:
        f.write(text)


def _deferred_record(num="6508", pr_number=""):
    path = wg.deferred_reset_record_path(REPO, num, "coding", pr_number=pr_number)
    assert os.path.isfile(path), "命中活跃会话必须登记推迟记录"
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def test_active_successor_defers_reset_and_keeps_dirty_worktree(repo, monkeypatch):
    wt = _wt(repo, "6508")
    _touch_dirty(wt)
    monkeypatch.setattr(cleanup, "_active_issue_sibling_tasks",
                        lambda *a, **k: {"t-successor"})

    removed = repogit.remove_issue_worktree_if_pushed(
        repo, "coding", "6508", task_id="t-predecessor")

    assert removed is False
    assert os.path.isdir(wt)
    with open(os.path.join(wt, "wip.txt"), encoding="utf-8") as f:
        assert f.read() == "uncommitted successor work"
    rec = _deferred_record("6508")
    assert rec["reset_deferred"] is True and rec["worktree_reset"] is False
    assert rec["active_sessions"] == ["t-successor"]
    assert rec["worktree"] == wt and rec["reason"] == "task_terminal"
    assert rec["scheduled_reset_trigger"] == "successor_session_terminal"
    assert rec["deferred_until"] is None


def test_no_successor_resets_with_archive_semantics(repo, monkeypatch):
    wt = _wt(repo, "6509")
    _touch_dirty(wt, "dirty before terminal cleanup")
    monkeypatch.setattr(cleanup, "_active_issue_sibling_tasks", lambda *a, **k: set())

    assert repogit.remove_issue_worktree_if_pushed(
        repo, "coding", "6509", task_id="t-only") is True

    assert not os.path.isdir(wt)
    art = os.path.join(workspace_repo_dir(repo), "artifacts",
                       "workspace-t-only.patch")
    assert os.path.isfile(art), "无活跃会话时仍须先落证据存档再删除"
    with open(art, encoding="utf-8") as f:
        assert "dirty before terminal cleanup" in f.read()
    assert not os.path.exists(
        wg.deferred_reset_record_path(repo, "6509", "coding"))


def test_deferred_reset_runs_at_successor_terminal(repo, monkeypatch):
    wt = _wt(repo, "6510")
    _touch_dirty(wt, "work carried by successor")
    monkeypatch.setattr(cleanup, "_active_issue_sibling_tasks",
                        lambda *a, **k: {"t-successor"})
    assert repogit.remove_issue_worktree_if_pushed(
        repo, "coding", "6510", task_id="t-predecessor") is False
    rec_path = wg.deferred_reset_record_path(repo, "6510", "coding")
    assert os.path.isfile(rec_path)

    # successor 进入终态：其自身清理不再有其他活跃兄弟 → 推迟的重置真正执行
    monkeypatch.setattr(cleanup, "_active_issue_sibling_tasks", lambda *a, **k: set())
    assert repogit.remove_issue_worktree_if_pushed(
        repo, "coding", "6510", task_id="t-successor") is True
    assert not os.path.isdir(wt)
    assert not os.path.exists(rec_path), "重置执行后推迟记录应被清理"


def test_unknown_active_sessions_fail_closed(repo, monkeypatch):
    wt = _wt(repo, "6511")
    _touch_dirty(wt)
    monkeypatch.setattr(cleanup, "_active_issue_sibling_tasks",
                        lambda *a, **k: None)

    assert repogit.remove_issue_worktree_if_pushed(
        repo, "coding", "6511", task_id="t-prev") is False
    assert os.path.isdir(wt)
    rec = _deferred_record("6511")
    assert rec["active_sessions"] == []
    assert rec["scheduled_reset_trigger"] == "patrol_ttl"
    assert rec["deferred_until"] is None


def test_live_lease_held_by_successor_defers(repo, monkeypatch):
    """successor 的执行态租约（持有者非当前任务）触发推迟，触发口径为租约到期。"""
    wt = _wt(repo, "6512")
    _touch_dirty(wt)
    assert repogit.begin_workspace_lease(wt, task_id="t-successor", owner="coding")
    monkeypatch.setattr(cleanup, "_active_issue_sibling_tasks", lambda *a, **k: set())
    try:
        assert repogit.remove_issue_worktree_if_pushed(
            repo, "coding", "6512", task_id="t-predecessor") is False
        assert os.path.isdir(wt)
        rec = _deferred_record("6512")
        assert rec["active_sessions"] == []
        assert rec["scheduled_reset_trigger"] == "lease_expiry"
        assert rec["deferred_until"]
    finally:
        repogit.release_workspace_lease(wt, task_id="t-successor")


def test_child_process_defers_with_child_exit_trigger(repo, monkeypatch):
    """仅当前任务子进程存活：推迟但记录不得虚构 successor 触发口径。"""
    wt = _wt(repo, "6513")
    _touch_dirty(wt)
    monkeypatch.setattr(repogit, "workspace_children_live", lambda *a, **k: True)
    monkeypatch.setattr(cleanup, "_active_issue_sibling_tasks", lambda *a, **k: set())

    assert repogit.remove_issue_worktree_if_pushed(
        repo, "coding", "6513", task_id="t-prev") is False
    assert os.path.isdir(wt)
    rec = _deferred_record("6513")
    assert rec["active_sessions"] == []
    assert rec["scheduled_reset_trigger"] == "child_process_exit"
    assert rec["deferred_until"] is None


def test_ttl_reclaim_clears_deferred_record_per_pr_workstation(repo, monkeypatch):
    """巡检 TTL 删除工作树后清掉对应 PR 工位的推迟记录，且不误清其它 PR 工位。"""
    wt = _wt(repo, "6514", pr_number="71")
    wg.record_deferred_reset(
        wt, repo, "6514", "coding", reason="task_terminal",
        active_sessions=["t-successor"], pr_number="71",
        trigger="successor_session_terminal")
    other = wg.deferred_reset_record_path(repo, "6514", "coding", pr_number="72")
    wg.record_deferred_reset(
        wt, repo, "6514", "coding", reason="task_terminal",
        active_sessions=["t-other"], pr_number="72",
        trigger="successor_session_terminal")
    own = wg.deferred_reset_record_path(repo, "6514", "coding", pr_number="71")
    assert os.path.isfile(own) and os.path.isfile(other)

    import shutil
    shutil.rmtree(wt)
    cleanup._clear_deferred_reset_for_removed_workdir(wt)

    assert not os.path.exists(own)
    assert os.path.isfile(other), "其它 PR 工位的推迟记录不得被误清"


def test_patrol_ttl_clears_deferred_record_for_non_pr_workstation(repo, monkeypatch):
    """巡检 TTL 删除无 PR 工位工作树后，清掉该工位的推迟记录。"""
    wt = _wt(repo, "6515")
    wg.record_deferred_reset(
        wt, repo, "6515", "coding", reason="task_terminal",
        active_sessions=["t-successor"], trigger="patrol_ttl")
    rec_path = wg.deferred_reset_record_path(repo, "6515", "coding")
    assert os.path.isfile(rec_path)

    stats = repogit.patrol_workspaces(ttl_hours=24, now=time.time() + 48 * 3600)

    assert stats["removed"] >= 1, "超 TTL、无在飞会话、工作区干净 → 巡检应回收"
    assert not os.path.isdir(wt)
    assert not os.path.exists(rec_path), "巡检删除工作树后推迟记录必须清除"
