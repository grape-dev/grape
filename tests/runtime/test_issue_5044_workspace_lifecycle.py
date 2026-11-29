"""Issue #5044：coding 执行期 worktree 存活、回收闸门与中途回收快照恢复。

验收覆盖：
- 执行态租约（begin/read/live/release）写入、心跳续期语义、过期释放；
- 巡检 `patrol_workspaces`：租约有效 / DB 有 running 任务 → 删不掉；
- 僵尸兜底 `_zombie_issue_dirs`：租约有效 / 活跃会话 → 不进入待删清单；
- 中途回收快照：`.skills` 等物化目录与未跟踪文件入档，快照失败拒绝删除；
- 恢复：从 artifacts 快照恢复 `.skills`；
- 终态清理释放租约。
夹具为真实本地 git（bare mirror + 本地源仓），零网络。
"""
import json
import os
import shutil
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
    _git(["commit", "-m", "init"], str(src))
    return src


@pytest.fixture(autouse=True)
def _patch(git_src, tmp_path, monkeypatch):
    monkeypatch.setattr("src.kernel.config.WORKSPACE_DIR", str(tmp_path / "ws"))
    monkeypatch.setattr(repogit, "clone_url_for", lambda repo_key: str(git_src))
    monkeypatch.setattr(repogit, "_active_workspace_sessions", lambda: set())
    monkeypatch.delenv("GRAPE_WORKSPACE_STRICT", raising=False)
    monkeypatch.delenv("GRAPE_WORKSPACE_TTL_HOURS", raising=False)
    monkeypatch.delenv("GRAPE_WORKSPACE_PATROL_INTERVAL", raising=False)
    monkeypatch.delenv("GRAPE_WORKSPACE_LEASE_HOURS", raising=False)
    monkeypatch.delenv("GRAPE_WORKSPACE_LEASE_HEARTBEAT_SECONDS", raising=False)
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Test User")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "test@example.com")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "Test User")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "test@example.com")
    yield


def _wt(num="5044", task_id="t-5044"):
    wt = repogit.ensure_issue_worktree(REPO, "coding", num, task_id=task_id)
    assert wt and os.path.isdir(wt)
    return wt


def _write_skills(wt, name="coding-cli-1"):
    d = os.path.join(wt, ".skills", name)
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "SKILL.md"), "w", encoding="utf-8") as f:
        f.write("# skill body\n")
    return d


# ===================== 租约原语 =====================

class TestWorkspaceLease:
    def test_write_read_live_and_release(self):
        wt = _wt()
        assert repogit.begin_workspace_lease(wt, task_id="t-a", owner="coding")
        assert os.path.isfile(os.path.join(wt, repogit.WORKSPACE_LEASE))
        lease = repogit._read_workspace_lease(wt)
        assert lease["task_id"] == "t-a"
        assert repogit.workspace_lease_live(wt)
        assert repogit.release_workspace_lease(wt, task_id="t-other") is False
        assert repogit.workspace_lease_live(wt), "非本任务不得释放他人租约"
        assert repogit.release_workspace_lease(wt, task_id="t-a") is True
        assert not repogit.workspace_lease_live(wt)

    def test_expired_lease_not_live(self):
        wt = _wt()
        assert repogit.begin_workspace_lease(wt, task_id="t-b", ttl_hours=-1)
        assert not repogit.workspace_lease_live(wt)

    def test_lease_heartbeat_renews_expiry(self, monkeypatch):
        monkeypatch.setenv("GRAPE_WORKSPACE_LEASE_HEARTBEAT_SECONDS", "0.05")
        wt = _wt(num="5056", task_id="t-hb")
        assert repogit.begin_workspace_lease(wt, task_id="t-hb", ttl_hours=0.001)
        first = repogit._read_workspace_lease(wt)
        time.sleep(0.25)
        second = repogit._read_workspace_lease(wt)
        assert second["heartbeat_at"] != first["heartbeat_at"], "心跳必须周期续期"
        assert float(second["expires_at"]) > float(first["expires_at"]), "续期必须延长过期时间"
        assert repogit.release_workspace_lease(wt, task_id="t-hb") is True

    def test_lease_is_not_counted_as_dirty(self):
        wt = _wt()
        repogit.begin_workspace_lease(wt, task_id="t-c")
        dirty, _b, _h = repogit._worktree_state(wt)
        assert dirty == 0, "租约文件不得让工作区被判脏"


# ===================== 巡检回收闸门 =====================

class TestPatrolGate:
    def test_patrol_keeps_workspace_with_live_lease(self):
        wt = _wt()
        repogit.begin_workspace_lease(wt, task_id="t-live")
        os.utime(wt, (0, 0))
        stats = repogit.patrol_workspaces(active_dirs=[], ttl_hours=1)
        assert os.path.isdir(wt), "执行态（租约有效）工作区执行期不得被巡检删除"
        assert stats["kept"] >= 1 and stats["removed"] == 0

    def test_patrol_keeps_workspace_with_running_task(self, monkeypatch):
        wt = _wt(num="5045")
        monkeypatch.setattr(repogit, "_active_workspace_sessions",
                            lambda: {(REPO, "coding", "5045")})
        os.utime(wt, (0, 0))
        repogit.patrol_workspaces(active_dirs=[], ttl_hours=1)
        assert os.path.isdir(wt), "DB 有 running 任务的工位不得被巡检删除"

    def test_patrol_recycles_expired_lease_and_snapshots_skills(self):
        wt = _wt(num="5046", task_id="t-old")
        _write_skills(wt)
        repogit.begin_workspace_lease(wt, task_id="t-old", ttl_hours=-1)
        os.utime(wt, (0, 0))
        stats = repogit.patrol_workspaces(active_dirs=[], ttl_hours=1)
        assert stats["removed"] >= 1, "租约过期的超期工作区应被回收"
        assert not os.path.isdir(wt)
        snap = os.path.join(workspace_repo_dir(REPO), "artifacts",
                            "workspace-t-old-patrol.snapshot")
        skill = os.path.join(snap, ".skills", "coding-cli-1", "SKILL.md")
        assert os.path.isfile(skill), "中途回收必须快照 .skills，不得静默丢失"
        os.makedirs(wt, exist_ok=True)  # 模拟重建工作区
        res = repogit.restore_workspace_platform_assets(snap, wt)
        assert res["ok"] and os.path.isfile(os.path.join(
            wt, ".skills", "coding-cli-1", "SKILL.md")), "快照必须可恢复"

    def test_patrol_refuses_delete_when_platform_snapshot_incomplete(self, monkeypatch):
        wt = _wt(num="5047", task_id="t-snapfail")
        _write_skills(wt)
        os.utime(wt, (0, 0))
        monkeypatch.setattr(repogit, "archive_workspace_platform_assets",
                            lambda *a, **k: None)
        stats = repogit.patrol_workspaces(active_dirs=[], ttl_hours=1)
        assert os.path.isdir(wt), "快照不完整时必须拒绝删除（fail-closed）"
        assert stats["kept"] >= 1


# ===================== 僵尸兜底闸门 =====================

class TestZombieGate:
    def test_zombie_skips_live_lease(self):
        wt = _wt(num="5048")
        repogit.begin_workspace_lease(wt, task_id="t-z")
        os.utime(wt, (0, 0))
        assert wt not in cleanup._zombie_issue_dirs(ttl=1)

    def test_zombie_skips_active_session(self, monkeypatch):
        wt = _wt(num="5049")
        os.utime(wt, (0, 0))
        monkeypatch.setattr(cleanup, "_active_issue_sessions",
                            lambda: {(REPO, "coding", "5049")})
        assert wt not in cleanup._zombie_issue_dirs(ttl=1)

    def test_zombie_failclosed_when_active_probe_errors(self, monkeypatch):
        wt = _wt(num="5059")
        os.utime(wt, (0, 0))
        def _boom():
            raise RuntimeError("db down")
        monkeypatch.setattr(cleanup, "_active_issue_sessions", _boom)
        assert wt not in cleanup._zombie_issue_dirs(ttl=1), \
            "活跃集合探测失败必须 fail-closed 保留工作区"

    def test_zombie_lists_idle_stale_dir(self):
        wt = _wt(num="5050")
        os.utime(wt, (0, 0))
        assert wt in cleanup._zombie_issue_dirs(ttl=1)


# ===================== worktree_guard 归档含 .skills =====================

class TestResetArchivePlatformAssets:
    def test_archive_includes_platform_assets_and_restores(self):
        wt = _wt(num="5051")
        _write_skills(wt)
        with open(os.path.join(wt, "note.txt"), "w", encoding="utf-8") as f:
            f.write("untracked body\n")
        res = wg.archive_worktree_before_reset(wt, REPO, "5051", "coding",
                                               reason="test")
        assert res["ok"], f"归档应成功: {res.get('error')}"
        archive_dir = res["archive_dir"]
        assert os.path.isfile(os.path.join(archive_dir, wg.PLATFORM_SNAPSHOT_DIR,
                                           ".skills", "coding-cli-1", "SKILL.md"))
        rec = res["record"]
        assert rec["platform_assets"] and rec["platform_snapshot"] == wg.PLATFORM_SNAPSHOT_DIR
        # 模拟重建后的空 worktree，从快照恢复
        import shutil
        shutil.rmtree(os.path.join(wt, ".skills"))
        out = wg.restore_platform_assets(archive_dir, wt)
        assert out["ok"] and os.path.isfile(os.path.join(
            wt, ".skills", "coding-cli-1", "SKILL.md"))

    def test_archive_platform_only_without_untracked_note(self):
        wt = _wt(num="5055")
        _write_skills(wt)
        res = wg.archive_worktree_before_reset(wt, REPO, "5055", "coding",
                                               reason="test")
        assert res["risk"], "仅含 .skills 的干净工作区必须纳入风险"
        assert res["ok"], f"归档应成功: {res.get('error')}"
        snap = os.path.join(res["archive_dir"], wg.PLATFORM_SNAPSHOT_DIR,
                            ".skills", "coding-cli-1", "SKILL.md")
        assert os.path.isfile(snap), "tracked 干净且无 note.txt 时也必须快照 .skills"

    def test_ensure_worktree_restores_skills_after_dir_loss(self):
        wt = _wt(num="5057", task_id="t-restore")
        _write_skills(wt)
        res = wg.archive_worktree_before_reset(wt, REPO, "5057", "coding",
                                               reason="test")
        assert res["ok"]
        shutil.rmtree(wt)
        rebuilt = repogit.ensure_issue_worktree(REPO, "coding", "5057",
                                                task_id="t-restore-2")
        assert rebuilt and os.path.isdir(rebuilt)
        assert os.path.isfile(os.path.join(
            rebuilt, ".skills", "coding-cli-1", "SKILL.md")), \
            "工作区重建后必须从最近快照恢复 .skills"

    def test_platform_snapshot_failure_refuses_reset(self, monkeypatch):
        wt = _wt(num="5052")
        _write_skills(wt)
        with open(os.path.join(wt, "note.txt"), "w", encoding="utf-8") as f:
            f.write("untracked body\n")
        monkeypatch.setattr(wg, "_snapshot_platform_assets",
                            lambda *a, **k: ([], "boom"))
        res = wg.archive_worktree_before_reset(wt, REPO, "5052", "coding",
                                               reason="test")
        assert res["ok"] is False
        assert not os.path.isdir(res.get("archive_dir") or ""), "失败残档应被清理"


# ===================== 终态释放租约 =====================

class TestTerminalRelease:
    def test_cleanup_releases_lease(self):
        wt = _wt(num="5053", task_id="t-term")
        repogit.begin_workspace_lease(wt, task_id="t-term")
        assert repogit.workspace_lease_live(wt)
        assert repogit.cleanup_issue_worktree(REPO, "coding", "5053") is True
        assert not os.path.isdir(wt)

    def test_cleanup_keeps_lease_when_guard_refuses(self, monkeypatch):
        wt = _wt(num="5058", task_id="t-guard")
        repogit.begin_workspace_lease(wt, task_id="t-guard")
        monkeypatch.setattr(wg, "archive_worktree_before_reset",
                            lambda *a, **k: {"risk": True, "ok": False,
                                             "error": "snapshot incomplete"})
        assert repogit.cleanup_issue_worktree(REPO, "coding", "5058") is False
        assert os.path.isdir(wt)
        assert repogit.workspace_lease_live(wt), \
            "守卫拒绝保留现场时租约不得提前释放"

    def test_terminal_cleanup_keeps_lease_released_on_failure(self, monkeypatch):
        wt = _wt(num="5054", task_id="t-term2")
        repogit.begin_workspace_lease(wt, task_id="t-term2")
        with open(os.path.join(wt, "a.txt"), "w", encoding="utf-8") as f:
            f.write("dirty")
        monkeypatch.setattr(repogit, "_archive_workspace_patch", lambda *a, **k: "")
        assert repogit.remove_issue_worktree_if_pushed(
            REPO, "coding", "5054", task_id="t-term2") is False
        assert os.path.isdir(wt), "存档失败必须保留现场"