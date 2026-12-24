"""Issue #7746：巡检回收覆盖 issues/<issue>/pr-<pr>/<agent> 工位。

用真实本地 git worktree 验证：
- 超 TTL 且干净的过期 PR 工位可回收，空壳目录同步清理；
- 逐 PR 判定：活跃 PR 工位保留，同 Issue 其它过期 PR 工位仍可回收；
- 租约有效、脏工作区、独有提交、归属不明、状态不可确认均保留；
- 无标记旧克隆/手工目录零误删。
路径断言全部使用 os.path/pathlib 组合，不依赖 POSIX 分隔符（Windows 兼容）。
"""
from __future__ import annotations

import json
import os
import subprocess
import time

import pytest

from src.domains.runtime.engine import cleanup, repogit
from src.domains.runtime.engine import worktree_guard as wg
from src.kernel.repo_key import workspace_repo_dir

REPO = "gitcode:owner/repo"
ISSUE = "7746"


def _git(args, cwd):
    return subprocess.run(["git", "-C", cwd] + args, capture_output=True, text=True)


@pytest.fixture
def git_src(tmp_path, monkeypatch):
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
    monkeypatch.setattr(cleanup, "_active_issue_sessions_full", lambda: set())
    for key in ("GRAPE_WORKSPACE_STRICT", "GRAPE_WORKSPACE_TTL_HOURS",
                "GRAPE_WORKSPACE_PATROL_INTERVAL", "GRAPE_WORKSPACE_LEASE_HOURS",
                "GRAPE_WORKSPACE_LEASE_HEARTBEAT_SECONDS"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Test User")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "test@example.com")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "Test User")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "test@example.com")
    repogit.clear_worktree_failure()
    yield src
    repogit.clear_worktree_failure()


def _wt(pr_number="", num=ISSUE, agent="coding"):
    wt = repogit.ensure_issue_worktree(
        REPO, agent, num, pr_number=pr_number, strict_delivery=False)
    assert wt and os.path.isdir(wt)
    _git(["config", "user.email", "test@example.com"], wt)
    _git(["config", "user.name", "Test User"], wt)
    return wt


def _old(path):
    os.utime(path, (0, 0))


def _write(path, name, body):
    with open(os.path.join(path, name), "w", encoding="utf-8") as f:
        f.write(body)


def test_patrol_reclaims_expired_clean_pr_and_keeps_active_pr(git_src, monkeypatch):
    repo_dir = workspace_repo_dir(REPO)
    wt_old = _wt("71")
    wt_active = _wt("72")
    wt_issue = _wt("")
    monkeypatch.setattr(
        cleanup, "_active_issue_sessions_full",
        lambda: {(REPO, "coding", ISSUE, "72")})
    wg.record_deferred_reset(
        wt_old, REPO, ISSUE, "coding", reason="task_terminal",
        active_sessions=["t-old"], pr_number="71", trigger="patrol_ttl")
    own_record = wg.deferred_reset_record_path(REPO, ISSUE, "coding", pr_number="71")
    other_record = wg.deferred_reset_record_path(REPO, ISSUE, "coding", pr_number="72")
    wg.record_deferred_reset(
        wt_active, REPO, ISSUE, "coding", reason="task_terminal",
        active_sessions=["t-active"], pr_number="72",
        trigger="patrol_ttl")
    for path in (wt_old, wt_active, wt_issue):
        _old(path)

    stats = repogit.patrol_workspaces(active_dirs=[], ttl_hours=1)

    assert stats["removed"] >= 1
    assert not os.path.isdir(wt_old), "过期干净的 PR 工位应被回收"
    assert os.path.isdir(wt_active), "同 Issue 活跃 PR 工位必须保留"
    assert not os.path.isdir(wt_issue), "无活跃任务的 issue 级工位也应回收"
    assert not os.path.exists(own_record), "被回收 PR 工位的推迟记录应清除"
    assert os.path.exists(other_record), "其它 PR 工位的推迟记录不得误清"
    pr_old_shell = os.path.dirname(wt_old)
    assert not os.path.isdir(pr_old_shell), "回收后空 pr-<n> 目录壳应清理"
    assert os.path.isdir(os.path.join(repo_dir, "issues", ISSUE, "pr-72"))


def test_patrol_keeps_risky_pr_workspaces(git_src, tmp_path):
    dirty = _wt("73")
    _write(dirty, "wip.txt", "uncommitted\n")
    _old(dirty)

    unique = _wt("74")
    _write(unique, "local.txt", "local commit\n")
    assert _git(["add", "local.txt"], unique).returncode == 0
    assert _git(["commit", "-m", "local work"], unique).returncode == 0
    _old(unique)

    leased = _wt("75")
    assert repogit.begin_workspace_lease(leased, task_id="t-lease")
    _old(leased)

    unmarked = _wt("76")
    os.remove(os.path.join(unmarked, repogit.WORKSPACE_MARKER))
    _old(unmarked)

    # 老标记缺失 pr_number 字段：无法确认 PR 归属 → 保守保留，不误删
    legacy = _wt("83")
    with open(os.path.join(legacy, repogit.WORKSPACE_MARKER),
              encoding="utf-8") as f:
        _legacy_marker = json.load(f)
    _legacy_marker.pop("pr_number", None)
    with open(os.path.join(legacy, repogit.WORKSPACE_MARKER), "w",
              encoding="utf-8") as f:
        json.dump(_legacy_marker, f)
    _old(legacy)

    manual = os.path.join(os.path.dirname(unmarked), "..", "pr-77", "coding")
    manual = os.path.abspath(manual)
    os.makedirs(manual, exist_ok=True)
    _write(manual, "work.txt", "manual directory\n")
    _old(manual)

    repogit.patrol_workspaces(active_dirs=[], ttl_hours=1)

    assert os.path.isdir(dirty), "有未提交改动的 PR 工位必须保留"
    with open(os.path.join(dirty, "wip.txt"), encoding="utf-8") as f:
        assert f.read() == "uncommitted\n"
    assert os.path.isdir(unique), "有独有提交的 PR 工位必须保留"
    assert os.path.isdir(leased), "租约有效的 PR 工位必须保留"
    assert os.path.isdir(unmarked), "无归属标记的旧 worktree 不得误删"
    assert os.path.isdir(legacy), "老标记缺失 pr_number 字段的工位须保守保留"
    assert os.path.isdir(manual), "无标记手工目录不得误删"
    with open(os.path.join(manual, "work.txt"), encoding="utf-8") as f:
        assert f.read() == "manual directory\n"
    assert repogit.release_workspace_lease(leased, task_id="t-lease") is True


def test_patrol_keeps_pr_with_unconfirmable_ownership_or_state(git_src):
    owner_mismatch = _wt("78")
    marker_path = os.path.join(owner_mismatch, repogit.WORKSPACE_MARKER)
    with open(marker_path, encoding="utf-8") as f:
        marker = json.load(f)
    marker["issue_number"] = "9999"
    with open(marker_path, "w", encoding="utf-8") as f:
        json.dump(marker, f)
    _old(owner_mismatch)

    broken_state = os.path.join(
        os.path.dirname(os.path.dirname(owner_mismatch)), "pr-79", "coding")
    os.makedirs(broken_state, exist_ok=True)
    with open(os.path.join(broken_state, ".git"), "w", encoding="utf-8") as f:
        f.write("gitdir: ./missing-gitdir\n")
    with open(os.path.join(broken_state, repogit.WORKSPACE_MARKER),
              "w", encoding="utf-8") as f:
        json.dump({"issue_number": ISSUE, "agent": "coding",
                   "task_id": "t-broken", "head_sha": "0" * 40}, f)
    _old(broken_state)

    repogit.patrol_workspaces(active_dirs=[], ttl_hours=1)

    assert os.path.isdir(owner_mismatch), "归属标记不符的工位不得回收"
    assert os.path.isdir(broken_state), "git 状态不可确认的工位不得回收"


def test_patrol_marker_and_disposal_carry_pr_dimension(git_src, monkeypatch):
    """标记写 pr_number；处置留痕的 payload 与幂等键都带 PR 维度。"""
    captured = []
    monkeypatch.setattr(
        "src.domains.runtime.engine.stall_observe.record_disposal_timeline",
        lambda **kw: captured.append(kw) or 0)

    wt = _wt("81")
    with open(os.path.join(wt, repogit.WORKSPACE_MARKER), encoding="utf-8") as f:
        marker = json.load(f)
    assert marker["pr_number"] == "81", "归属标记必须写入 PR 维度"
    wt_issue = _wt("")
    with open(os.path.join(wt_issue, repogit.WORKSPACE_MARKER),
              encoding="utf-8") as f:
        assert json.load(f)["pr_number"] == ""

    for path in (wt, wt_issue):
        _old(path)
    stats = repogit.patrol_workspaces(active_dirs=[], ttl_hours=1)

    assert stats["removed"] >= 2
    assert not os.path.isdir(wt) and not os.path.isdir(wt_issue)
    keys = [c.get("idempotency_key") or "" for c in captured]
    assert any(":pr-81:" in k for k in keys), keys
    payloads = [c.get("extra") or {} for c in captured]
    assert any(p.get("pr_number") == "81" for p in payloads), payloads
    # issue 级工位（无 PR）不写 pr 维度键段
    assert any(":pr-" not in k and "workspace_reclaim" in k for k in keys), keys
