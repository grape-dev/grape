import json
import os
import subprocess
import sys
import time

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.domains.runtime.engine import cleanup, repogit
from src.domains.runtime.engine import worktree_guard as wg
from src.kernel.repo_key import workspace_repo_dir

REPO = "gitcode:owner/repo"
_REAL_ACTIVE_SESSIONS = cleanup._active_issue_sessions
_REAL_ACTIVE_TASK_WORKDIRS = cleanup._active_task_workdirs
_REAL_RG_ACTIVE_TASK_WORKDIRS = repogit._active_task_workdirs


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
    _git(["commit", "-m", "init"], str(src))
    return src


@pytest.fixture(autouse=True)
def _patch(git_src, tmp_path, monkeypatch):
    monkeypatch.setattr("src.kernel.config.WORKSPACE_DIR", str(tmp_path / "ws"))
    monkeypatch.setattr(repogit, "clone_url_for", lambda repo_key: str(git_src))
    monkeypatch.setattr(repogit, "_active_workspace_sessions", lambda: set())
    monkeypatch.setattr(cleanup, "_active_issue_sessions", lambda: set())
    monkeypatch.setattr(cleanup, "_active_task_workdirs",
                        lambda exclude_task_id="": set())
    monkeypatch.setattr(repogit, "_active_task_workdirs",
                        lambda exclude_task_id="": set())
    for _v in ("GRAPE_WORKSPACE_STRICT", "GRAPE_WORKSPACE_TTL_HOURS",
               "GRAPE_WORKSPACE_PATROL_INTERVAL", "GRAPE_WORKSPACE_LEASE_HOURS",
               "GRAPE_WORKSPACE_LEASE_HEARTBEAT_SECONDS",
               "GRAPE_WORKSPACE_CHILD_TTL_SECONDS"):
        monkeypatch.delenv(_v, raising=False)
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Test User")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "test@example.com")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "Test User")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "test@example.com")
    yield


def _wt(num, task_id=None):
    wt = repogit.ensure_issue_worktree(REPO, "coding", num,
                                       task_id=task_id or f"t-{num}")
    assert wt and os.path.isdir(wt)
    return wt


def _touch_old(path):
    os.utime(path, (0, 0))


def _task_row(task_id, issue_session_id, status, cwd=""):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        if issue_session_id:
            c.execute(
                "INSERT OR IGNORE INTO issue_agent_session "
                "(id, repo_key, agent_type, issue_id) VALUES (?,?,?,?)",
                (issue_session_id, REPO, "coding", issue_session_id.split(":")[-1]))
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, prompt,"
            " repo_key, agent_type, issue_session_id, status, cwd)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (task_id, "s-" + task_id, 1, "p", REPO, "coding",
             issue_session_id, status, cwd))
        db.commit()


def _drop_rows(task_ids, session_ids=()):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        for tid in task_ids:
            c.execute("DELETE FROM agent_tasks WHERE id=?", (tid,))
        for sid in session_ids:
            c.execute("DELETE FROM issue_agent_session WHERE id=?", (sid,))
        db.commit()


def test_empty_status_task_is_not_a_reclaim_candidate(monkeypatch):
    monkeypatch.setattr(cleanup, "_active_issue_sessions", _REAL_ACTIVE_SESSIONS)
    live_wt = _wt("687501")
    done_wt = _wt("687502")
    _task_row("t-687501", "687501", "", cwd=live_wt)
    _task_row("t-687502", "687502", "completed", cwd=done_wt)
    try:
        _touch_old(live_wt)
        _touch_old(done_wt)
        found = set(cleanup._zombie_issue_dirs(ttl=1))
        assert live_wt not in found, "status 为空的未终态任务必须保住工作区"
        assert done_wt in found, "仅终态任务目录才进回收候选池"
    finally:
        _drop_rows(["t-687501", "t-687502"], ["687501", "687502"])


def test_active_task_cwd_keeps_workspace(monkeypatch):
    wt = _wt("687503")
    _touch_old(wt)
    monkeypatch.setattr(cleanup, "_active_task_workdirs",
                        lambda exclude_task_id="": {os.path.realpath(wt)})
    monkeypatch.setattr(repogit, "_active_task_workdirs",
                        lambda exclude_task_id="": {os.path.realpath(wt)})
    assert wt not in cleanup._zombie_issue_dirs(ttl=1)
    repogit.patrol_workspaces(active_dirs=[], ttl_hours=1)
    assert os.path.isdir(wt), "未终态任务占用的 cwd 不得被巡检回收"
    assert repogit.cleanup_issue_worktree(
        REPO, "coding", "687503",
        active_workdirs={os.path.realpath(wt)}) is False
    assert os.path.isdir(wt)


def test_patrol_archives_unpushed_commits_before_reclaim():
    wt = _wt("687504")
    with open(os.path.join(wt, "local_only.txt"), "w", encoding="utf-8") as f:
        f.write("unpushed\n")
    _git(["add", "-A"], wt)
    _git(["commit", "-m", "local only"], wt)
    assert not (_git(["status", "--porcelain"], wt).stdout or "").strip()
    unpushed_head = _git(["rev-parse", "HEAD"], wt).stdout.strip()
    _touch_old(wt)

    stats = repogit.patrol_workspaces(active_dirs=[], ttl_hours=1)
    assert stats["removed"] >= 1
    assert not os.path.isdir(wt), "超期且无在飞任务的工作区应被回收"

    issue_archive = os.path.join(workspace_repo_dir(REPO), ".grape", "archive",
                                 "687504")
    snapshots = [os.path.join(issue_archive, d) for d in os.listdir(issue_archive)
                 if os.path.isdir(os.path.join(issue_archive, d))]
    assert snapshots, "回收前必须落归档（bundle/manifest）"
    with open(os.path.join(snapshots[0], "manifest.json"), encoding="utf-8") as f:
        record = json.load(f)
    assert record["reset_reason"] == "patrol_ttl"
    assert record["bundle_path"] and os.path.isfile(record["bundle_path"])
    assert record["archived_at"]
    assert record.get("head") == unpushed_head, "bundle 必须对应未推送的本地 HEAD"
    with open(os.path.join(issue_archive, "coding-reset.json"),
              encoding="utf-8") as f:
        latest = json.load(f)
    assert latest["reset_reason"] == "patrol_ttl"
    assert latest["bundle_path"] == record["bundle_path"]
    assert latest["archived_at"] == record["archived_at"]


def test_patrol_refuses_reclaim_when_archive_incomplete(monkeypatch):
    wt = _wt("687505")
    _touch_old(wt)
    monkeypatch.setattr(wg, "archive_worktree_before_reset",
                        lambda *a, **k: {"risk": True, "ok": False,
                                         "error": "bundle create failed",
                                         "bundle_path": "", "archive_dir": "",
                                         "record": {}})
    stats = repogit.patrol_workspaces(active_dirs=[], ttl_hours=1)
    assert os.path.isdir(wt), "归档失败必须保留现场"
    assert stats["kept"] >= 1 and stats["removed"] == 0


def test_lease_heartbeat_renews_across_ttl_boundary(monkeypatch):
    monkeypatch.setenv("GRAPE_WORKSPACE_LEASE_HEARTBEAT_SECONDS", "0.05")
    wt = _wt("687506")
    assert repogit.begin_workspace_lease(wt, task_id="t-long", ttl_hours=0.0005)
    time.sleep(2.6)
    assert repogit.workspace_lease_live(wt) is True
    _touch_old(wt)
    repogit.patrol_workspaces(active_dirs=[], ttl_hours=1)
    assert os.path.isdir(wt)
    assert repogit.release_workspace_lease(wt, task_id="t-long") is True


def test_reuse_gate_excludes_current_task(monkeypatch, tmp_path):
    monkeypatch.setattr(cleanup, "_active_task_workdirs", _REAL_ACTIVE_TASK_WORKDIRS)
    monkeypatch.setattr(repogit, "_active_task_workdirs",
                        _REAL_RG_ACTIVE_TASK_WORKDIRS)
    wt = tmp_path / "wt"
    wt.mkdir()
    _task_row("t-self", "687507", "running", cwd=str(wt))
    _task_row("t-687507-q", "687507", "queued", cwd=str(wt))
    try:
        assert os.path.realpath(str(wt)) in cleanup._active_task_workdirs()
        assert repogit.workspace_in_flight(
            str(wt), REPO, "687507", "coding", exclude_task_id="t-self") is False
        _task_row("t-687507-peer", "687507", "dispatched", cwd=str(wt))
        assert repogit.workspace_in_flight(
            str(wt), REPO, "687507", "coding", exclude_task_id="t-self") is True
    finally:
        _drop_rows(["t-self", "t-687507-q", "t-687507-peer"], ["687507"])


def test_cleanup_gate_excludes_current_task_but_blocks_sibling(monkeypatch):
    monkeypatch.setattr(cleanup, "_active_task_workdirs", _REAL_ACTIVE_TASK_WORKDIRS)
    monkeypatch.setattr(repogit, "_active_task_workdirs",
                        _REAL_RG_ACTIVE_TASK_WORKDIRS)
    wt = _wt("687509", task_id="t-687509-self")
    _task_row("t-687509-self", "687509", "running", cwd=wt)
    try:
        assert repogit.cleanup_issue_worktree(
            REPO, "coding", "687509", task_id="t-687509-self") is True, \
            "自身 running 行不得阻止该任务的交付基线重置清理工位"
        assert not os.path.isdir(wt)
        wt2 = _wt("687510", task_id="t-687510-self")
        _task_row("t-687510-self", "687510", "running", cwd=wt2)
        _task_row("t-687510-peer", "687510", "dispatched", cwd=wt2)
        try:
            assert repogit.cleanup_issue_worktree(
                REPO, "coding", "687510", task_id="t-687510-self") is False
            assert os.path.isdir(wt2), "同工位兄弟 dispatched 任务仍在写 → 保留"
        finally:
            _drop_rows(["t-687510-self", "t-687510-peer"], ["687510"])
    finally:
        _drop_rows(["t-687509-self"], ["687509"])


def test_cleanup_gate_self_exclusion_wins_over_active_workdirs(monkeypatch):
    monkeypatch.setattr(cleanup, "_active_task_workdirs", _REAL_ACTIVE_TASK_WORKDIRS)
    monkeypatch.setattr(repogit, "_active_task_workdirs",
                        _REAL_RG_ACTIVE_TASK_WORKDIRS)
    wt = _wt("687511", task_id="t-687511-self")
    _task_row("t-687511-self", "687511", "running", cwd=wt)
    try:
        assert repogit.cleanup_issue_worktree(
            REPO, "coding", "687511", task_id="t-687511-self",
            active_workdirs={os.path.realpath(wt)}) is True, \
            "含自身的扫描面全集不得把当前任务自锁成「别人在写」"
        assert not os.path.isdir(wt)
        wt2 = _wt("687512", task_id="t-687512-self")
        _task_row("t-687512-self", "687512", "running", cwd=wt2)
        _task_row("t-687512-peer", "687512", "dispatched", cwd=wt2)
        try:
            assert repogit.cleanup_issue_worktree(
                REPO, "coding", "687512", task_id="t-687512-self",
                active_workdirs={os.path.realpath(wt2)}) is False
            assert os.path.isdir(wt2), "兄弟 dispatched 任务仍在写 → 保留"
        finally:
            _drop_rows(["t-687512-self", "t-687512-peer"], ["687512"])
    finally:
        _drop_rows(["t-687511-self"], ["687511"])


def test_terminal_statuses_derive_from_kernel(monkeypatch):
    from src.kernel import task_states
    assert cleanup.TERMINAL_TASK_STATUSES is task_states.TERMINAL_TASK_STATUSES
    monkeypatch.setattr(cleanup, "_active_issue_sessions", _REAL_ACTIVE_SESSIONS)
    monkeypatch.setattr(cleanup, "_active_task_workdirs", _REAL_ACTIVE_TASK_WORKDIRS)
    wt = _wt("687508")
    _task_row("t-687508", "687508", "blocked", cwd=wt)
    try:
        _touch_old(wt)
        assert wt in set(cleanup._zombie_issue_dirs(ttl=1)), \
            "blocked 属 kernel 终态，其 cwd 不得留在保护集合里"
    finally:
        _drop_rows(["t-687508"], ["687508"])


def test_non_terminal_status_sql_returns_params_with_predicate(monkeypatch):
    sql, params = cleanup._non_terminal_status_sql("t.status")
    assert isinstance(sql, str) and isinstance(params, tuple)
    assert params == tuple(cleanup.TERMINAL_TASK_STATUSES)
    assert sql.count("?") == len(params), "谓词占位符数量必须与返回参数一致"
    assert "t.status" in sql
    monkeypatch.setattr(cleanup, "_active_issue_sessions", _REAL_ACTIVE_SESSIONS)
    monkeypatch.setattr(cleanup, "_active_task_workdirs", _REAL_ACTIVE_TASK_WORKDIRS)
    assert isinstance(cleanup._active_issue_sessions(), set)
    assert cleanup._query_active_issue_sessions(
        where=" AND t.id=?", params=("__nonexistent_task__",)) == []
    assert isinstance(cleanup._active_task_workdirs(), set)
    assert isinstance(
        cleanup._active_task_workdirs(exclude_task_id="__nonexistent_task__"), set)


def test_patrol_skips_snapshot_when_guard_rejects_dirty(monkeypatch):
    wt = _wt("687513", task_id="t-687513")
    os.makedirs(os.path.join(wt, ".skills", "coding-cli-1"), exist_ok=True)
    with open(os.path.join(wt, ".skills", "coding-cli-1", "SKILL.md"), "w",
              encoding="utf-8") as f:
        f.write("# skill body\n")
    with open(os.path.join(wt, "a.txt"), "w", encoding="utf-8") as f:
        f.write("dirty change")
    _touch_old(wt)
    calls = []
    orig = repogit.archive_workspace_platform_assets

    def _guard_archive(*args, **kwargs):
        calls.append((args, kwargs))
        return orig(*args, **kwargs)

    monkeypatch.setattr(repogit, "archive_workspace_platform_assets", _guard_archive)
    stats = repogit.patrol_workspaces(active_dirs=[], ttl_hours=1)
    assert os.path.isdir(wt), "dirty 目录必须保留现场"
    assert stats["removed"] == 0 and stats["kept"] >= 1
    assert not calls, "guard 拒绝的目录不得触发平台资产快照"
    snap = os.path.join(workspace_repo_dir(REPO), "artifacts",
                        "workspace-t-687513-patrol.snapshot")
    assert not os.path.isdir(snap)


def test_archive_platform_assets_keeps_prior_snapshot_on_copy_failure(monkeypatch):
    src = _wt("687514", task_id="t-687514")
    skill = os.path.join(src, ".skills", "coding-cli-1", "SKILL.md")
    os.makedirs(os.path.dirname(skill), exist_ok=True)
    with open(skill, "w", encoding="utf-8") as f:
        f.write("old-content\n")
    snap = repogit.archive_workspace_platform_assets(
        src, REPO, task_id="t-687514")
    assert snap and os.path.isdir(snap)
    with open(skill, "w", encoding="utf-8") as f:
        f.write("new-content\n")

    def _boom(*args, **kwargs):
        raise OSError("copytree failed mid-way")

    monkeypatch.setattr(repogit.shutil, "copytree", _boom)
    assert repogit.archive_workspace_platform_assets(
        src, REPO, task_id="t-687514") is None
    assert os.path.isdir(snap), "复制失败不得删除上一轮快照目录"
    with open(os.path.join(snap, ".skills", "coding-cli-1", "SKILL.md"),
              encoding="utf-8") as f:
        assert f.read() == "old-content\n", "复制失败必须完整保留旧快照内容"
    assert os.path.isfile(os.path.join(snap, "manifest.json"))
    art_dir = os.path.dirname(snap)
    leftovers = [n for n in os.listdir(art_dir) if ".tmp-" in n or ".bak-" in n]
    assert not leftovers, f"临时/备份目录必须清理: {leftovers}"
