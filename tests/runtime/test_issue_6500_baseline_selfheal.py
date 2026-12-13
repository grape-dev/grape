"""Issue #6500：workspace baseline mismatch 自动恢复（决定/应用分离）+ 派发前预检。

覆盖 Spec（Issue 评论 208558372）验收：
1. baseline mismatch 时自动重置/重放 dirty patch，重试一次再判死（决定/执行分离）；
2. 派发前工作区一致性预检：head 可解析、无占用（Windows 占用/残留锁走重建而非判死）；
3. mismatch 文案全量透出 ahead/behind（消除 200 字符截断误读）；
4. 重置保留 dirty.patch/untracked 快照（对齐 #6372）。
"""
import os
import subprocess

import pytest

from src.domains.runtime.engine import repogit, worktree_guard as wg
from src.domains.runtime.engine.repogit import WorkspaceBaselineError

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
    _git(["config", "receive.denyCurrentBranch", "ignore"], str(src))
    (src / "a.txt").write_text("v1", encoding="utf-8")
    _git(["add", "-A"], str(src))
    _git(["commit", "-m", "init"], str(src))
    return src


@pytest.fixture(autouse=True)
def _patch(git_src, tmp_path, monkeypatch):
    monkeypatch.setattr("src.kernel.config.WORKSPACE_DIR", str(tmp_path / "ws"))
    monkeypatch.setattr(repogit, "clone_url_for", lambda repo_key: str(git_src))
    monkeypatch.delenv("GRAPE_WORKSPACE_STRICT", raising=False)
    monkeypatch.delenv("GRAPE_WORKSPACE_TTL_HOURS", raising=False)
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Test User")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "test@example.com")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "Test User")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "test@example.com")
    yield


def _wt(num, **kw):
    wt = repogit.ensure_issue_worktree(REPO, "coding", num, **kw)
    assert wt, "ensure_issue_worktree(coding) 应成功预置 worktree"
    return wt


def _commit(wt, name, text):
    with open(os.path.join(wt, name), "w", encoding="utf-8") as f:
        f.write(text)
    _git(["add", "-A"], wt)
    r = _git(["commit", "-m", f"add {name}"], wt)
    assert r.returncode == 0, r.stderr
    return _git(["rev-parse", "HEAD"], wt).stdout.strip()


def _advance_base(git_src, text, path="base-only.txt"):
    (git_src / path).write_text(text, encoding="utf-8")
    _git(["add", "-A"], str(git_src))
    _git(["commit", "-m", f"base -> {text}"], str(git_src))
    return _git(["rev-parse", "HEAD"], str(git_src)).stdout.strip()


def _counts(wt):
    out = _git(["rev-list", "--left-right", "--count", "HEAD...origin/main"], wt).stdout
    a, b = out.split()[:2]
    return int(a), int(b)


def _corrupt_head(wt):
    gd = wg._worktree_gitdir(wt)
    assert gd, "worktree gitdir 必须可解析"
    with open(os.path.join(gd, "HEAD"), "w", encoding="utf-8") as f:
        f.write("ref: refs/heads/nonexistent\n")


# --------------------------------------------------------------------------
# 1) 派发前一致性预检
# --------------------------------------------------------------------------

def test_precheck_ok_for_healthy_worktree(git_src):
    wt = _wt("6500a")
    res = wg.precheck_workspace_consistency(wt)
    assert res["action"] == wg.PRECHECK_OK
    assert res["ok"] is True
    assert res["head_resolvable"] is True
    assert res["lock_files"] == []


def test_precheck_detects_unresolvable_head(git_src):
    wt = _wt("6500b")
    _corrupt_head(wt)
    res = wg.precheck_workspace_consistency(wt)
    assert res["action"] == wg.PRECHECK_REBUILD
    assert res["reason"] == wg.PRECHECK_REASON_HEAD_UNRESOLVABLE
    assert res["head_resolvable"] is False


def test_precheck_detects_occupied_lock(git_src):
    wt = _wt("6500c")
    gd = wg._worktree_gitdir(wt)
    open(os.path.join(gd, "index.lock"), "w").close()
    res = wg.precheck_workspace_consistency(wt)
    assert res["action"] == wg.PRECHECK_REBUILD
    assert res["reason"] == wg.PRECHECK_REASON_OCCUPIED
    assert res["lock_files"], "必须报告占用的锁文件"


# --------------------------------------------------------------------------
# 2) 决定/执行分离：head 篡改 → 自动重建成功而非 failed
# --------------------------------------------------------------------------

def test_ensure_recovers_corrupted_head_instead_of_failing(git_src):
    wt = _wt("6500d")
    _corrupt_head(wt)
    _advance_base(git_src, "v2")
    # 旧行为：直接抛 WorkspaceBaselineError（head_unreachable）判死。
    got = repogit.ensure_issue_worktree(REPO, "coding", "6500d")
    assert got == wt, "head 篡改后应自动重建并返回工作区"
    assert _git(["rev-parse", "HEAD"], wt).returncode == 0, "HEAD 必须已修复可解析"
    ahead, behind = _counts(wt)
    assert behind == 0, "重建后必须对齐基线"
    # 自动恢复由「预检→重建」或「决定/应用→重建」其一完成，二者都不得判死。
    _m = repogit.workspace_metrics()
    assert (_m["precheck_rebuild"] >= 1 or _m["baseline_recovery_succeeded"] >= 1)


def test_try_baseline_recovery_dirty_worktree(git_src):
    """包装层恢复：脏工作区 mismatch → 存档+重置+重放后返回工作区（重试一次）。"""
    wt = _wt("6500r")
    with open(os.path.join(wt, "a.txt"), "w", encoding="utf-8") as f:
        f.write("local-edit")
    _advance_base(git_src, "v2")
    _git(["fetch", "origin", "main"], wt)
    err = WorkspaceBaselineError(
        "6500r", wt, "main", "feat/issue-6500r@deadbeef", 0, 1,
        reason="stale_baseline_dirty")
    got = repogit._try_baseline_recovery(REPO, "coding", "6500r", err)
    assert got == wt, "可自愈的脏工作区必须自动重建后返回"
    assert _git(["rev-parse", "HEAD"], wt).returncode == 0
    with open(os.path.join(wt, "a.txt"), encoding="utf-8") as f:
        assert f.read() == "local-edit", "dirty patch 必须被重放"
    assert _counts(wt)[1] == 0
    assert repogit.workspace_metrics()["baseline_recovery_succeeded"] >= 1


def test_ensure_recovers_stale_lock_by_rebuild(git_src):
    wt = _wt("6500e")
    gd = wg._worktree_gitdir(wt)
    lock = os.path.join(gd, "index.lock")
    open(lock, "w").close()
    got = repogit.ensure_issue_worktree(REPO, "coding", "6500e")
    assert got == wt
    assert not os.path.exists(lock), "残留锁必须被清理，工作区重建成功"
    assert _git(["rev-parse", "HEAD"], wt).returncode == 0


# --------------------------------------------------------------------------
# 3) 重置保留 dirty.patch/untracked 快照并重放
# --------------------------------------------------------------------------

def test_decide_reset_replay_for_dirty_worktree(git_src):
    wt = _wt("6500f")
    with open(os.path.join(wt, "a.txt"), "w", encoding="utf-8") as f:
        f.write("local-edit")
    with open(os.path.join(wt, "untracked.txt"), "w", encoding="utf-8") as f:
        f.write("u")
    dec = wg.decide_baseline_recovery_reconcile(
        wt, expected_baseline="main", actual_head="feat/issue-6500f@deadbeef",
        ahead=None, behind=1, reason="stale_baseline_dirty")
    assert dec["action"] == wg.BASELINE_RECOVERY_RESET_REPLAY
    assert dec["dirty"] >= 1
    assert dec["untracked"] >= 1


def test_apply_dirty_reconcile_preserves_snapshot_and_replays(git_src):
    wt = _wt("6500g")
    with open(os.path.join(wt, "a.txt"), "w", encoding="utf-8") as f:
        f.write("local-edit")
    with open(os.path.join(wt, "untracked.txt"), "w", encoding="utf-8") as f:
        f.write("u")
    _advance_base(git_src, "v2")  # 基线只新增文件，不触碰 a.txt → 补丁可干净重放
    _git(["fetch", "origin", "main"], wt)

    dec = wg.decide_baseline_recovery_reconcile(
        wt, expected_baseline="main", actual_head="feat/issue-6500g@deadbeef",
        ahead=None, behind=1, reason="stale_baseline_dirty")
    res = wg.apply_baseline_recovery_reconcile(
        wt, REPO, "6500g", "coding", dec, reason="baseline_mismatch_rebuild")
    assert res["ok"], res
    assert res["behind"] == 0
    # 未提交改动被重放（内容保留）
    with open(os.path.join(wt, "a.txt"), encoding="utf-8") as f:
        assert f.read() == "local-edit"
    # 未跟踪文件不受 reset 影响，仍在现场
    assert os.path.isfile(os.path.join(wt, "untracked.txt"))
    # 归档快照（dirty.patch / manifest）已落盘（对齐 #6372）
    assert res["dirty_patch"] and os.path.isfile(res["dirty_patch"])
    assert res["archive_dir"] and os.path.isdir(res["archive_dir"])


# --------------------------------------------------------------------------
# 4) 边界：有未推送本地提交的真分叉仍 fail-closed（不因新逻辑丢提交）
# --------------------------------------------------------------------------

def test_committed_divergence_still_fails_closed(git_src):
    wt = _wt("6500h")
    _commit(wt, "a.txt", "local-conflict")
    _advance_base(git_src, "v2", path="a.txt")
    with pytest.raises(WorkspaceBaselineError) as ei:
        repogit.ensure_issue_worktree(REPO, "coding", "6500h")
    assert ei.value.reason == "diverged_unaligned"


def test_decide_unrecoverable_for_committed_divergence(git_src):
    wt = _wt("6500i")
    _commit(wt, "a.txt", "local-conflict")
    _advance_base(git_src, "v2", path="a.txt")
    dec = wg.decide_baseline_recovery_reconcile(
        wt, expected_baseline="main", actual_head="feat/issue-6500i@deadbeef",
        ahead=1, behind=1, reason="diverged_unaligned")
    assert dec["action"] == wg.BASELINE_RECOVERY_UNRECOVERABLE


# --------------------------------------------------------------------------
# 5) mismatch 文案全量透出 ahead/behind（消除 200 字符截断）
# --------------------------------------------------------------------------

def test_baseline_error_full_ahead_behind_no_truncation():
    err = WorkspaceBaselineError(6500, "/tmp/wt", "weekly-mys",
                                 "feat/issue-6500@abc123", 123, 476, "diverged")
    line = err.format_one_line()
    assert "ahead=123" in line
    assert "behind=476" in line, "behind=476 不能被截断误读成 behind=4"
    parsed = repogit.parse_baseline_error_text(line)
    assert parsed["ahead"] == 123
    assert parsed["behind"] == 476