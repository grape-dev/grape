import logging
import os
import shutil
import subprocess
import time

import pytest

from src.domains.runtime.engine import cleanup, repogit
from src.domains.runtime.engine import worktree_guard as wg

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
    monkeypatch.setattr(cleanup, "_active_issue_sessions", lambda: set())
    for _v in ("GRAPE_WORKSPACE_STRICT", "GRAPE_WORKSPACE_TTL_HOURS",
               "GRAPE_WORKSPACE_PATROL_INTERVAL", "GRAPE_WORKSPACE_LEASE_HOURS",
               "GRAPE_WORKSPACE_LEASE_HEARTBEAT_SECONDS"):
        monkeypatch.delenv(_v, raising=False)
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Test User")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "test@example.com")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "Test User")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "test@example.com")
    yield


def _wt(num):
    wt = repogit.ensure_issue_worktree(REPO, "coding", num, task_id=f"t-{num}")
    assert wt and os.path.isdir(wt)
    return wt


def _touch_old(path):
    os.utime(path, (0, 0))


def _write(wt, name, body):
    with open(os.path.join(wt, name), "w", encoding="utf-8") as f:
        f.write(body)


def _write_skills(wt, name="coding-cli-1"):
    d = os.path.join(wt, ".skills", name)
    os.makedirs(d, exist_ok=True)
    _write(d, "SKILL.md", "# skill body\n")
    return d


def test_long_task_lease_heartbeat_keeps_workspace(monkeypatch):
    monkeypatch.setenv("GRAPE_WORKSPACE_LEASE_HEARTBEAT_SECONDS", "0.05")
    wt = _wt("6447")
    assert repogit.begin_workspace_lease(wt, task_id="t-long", ttl_hours=0.001)
    first = repogit._read_workspace_lease(wt)
    time.sleep(0.2)
    second = repogit._read_workspace_lease(wt)
    assert second["heartbeat_at"] != first["heartbeat_at"]
    assert float(second["expires_at"]) > float(first["expires_at"])
    _touch_old(wt)
    assert wt not in cleanup._zombie_issue_dirs(ttl=1)
    repogit.patrol_workspaces(active_dirs=[], ttl_hours=1)
    assert os.path.isdir(wt), "执行态工作区不得被回收"
    assert repogit.release_workspace_lease(wt, task_id="t-long") is True


def test_dirty_worktree_skips_reclaim_with_alert(caplog):
    wt = _wt("6448")
    _write(wt, "a.txt", "changed\n")
    _write(wt, "helper.py", "h = 1\n")
    with caplog.at_level(logging.WARNING):
        decision = wg.workspace_reclaim_guard(wt)
    assert decision["allow"] is False and decision["reason"] == "dirty"
    assert decision["dirty"] >= 1 and decision["untracked"] >= 1
    assert "workspace/reset" in decision["alert"]
    assert any("reclaim skipped" in r.getMessage() for r in caplog.records)
    assert wg.guard_issue_workdir_removal(
        wt, reason="zombie_ttl", skip_if_dirty=True) is False
    assert os.path.isdir(wt)
    with open(os.path.join(wt, "helper.py"), encoding="utf-8") as f:
        assert f.read() == "h = 1\n"


def test_reclaim_is_per_issue_dirty_kept_clean_removed():
    dirty_wt = _wt("6449")
    clean_wt = _wt("6450")
    _write(dirty_wt, "helper.py", "h = 1\n")
    _touch_old(dirty_wt)
    _touch_old(clean_wt)
    found = set(cleanup._zombie_issue_dirs(ttl=1))
    assert dirty_wt in found and clean_wt in found, "无租约/无活跃任务的超期目录应入待检清单"
    kept, removed = [], []
    for p in found:
        if not wg.guard_issue_workdir_removal(p, reason="zombie_ttl",
                                               skip_if_dirty=True):
            kept.append(p)
            continue
        shutil.rmtree(p, ignore_errors=True)
        removed.append(p)
    assert dirty_wt in kept and os.path.isdir(dirty_wt)
    assert os.path.isfile(os.path.join(dirty_wt, "helper.py")), "未跟踪改动不得丢失"
    assert clean_wt in removed and not os.path.isdir(clean_wt)
    assert os.path.isdir(dirty_wt), "脏工作区不得因同批其它 issue 回收被合并删除"


def test_patrol_keeps_dirty_reclaims_clean_independently():
    dirty_wt = _wt("6451")
    clean_wt = _wt("6452")
    _write_skills(clean_wt)
    _write(dirty_wt, "helper.py", "h = 1\n")
    _touch_old(dirty_wt)
    _touch_old(clean_wt)
    stats = repogit.patrol_workspaces(active_dirs=[], ttl_hours=1)
    assert os.path.isdir(dirty_wt), "巡检不得回收带未提交改动的工作区"
    assert os.path.isfile(os.path.join(dirty_wt, "helper.py"))
    assert not os.path.isdir(clean_wt), "仅平台物化目录的干净超期工作区应回收"
    assert stats["removed"] >= 1
