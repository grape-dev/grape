"""Issue #5266：reset 恢复链路 dirty.patch 自动对账测试。

覆盖：
- clean：回放红线提交后自动 git apply archive dirty.patch，回执 clean；
- conflict：apply 冲突时 git apply --reject 保留 .rej 现场，回执 conflict + 冲突文件；
- 幂等：改动已在工作区 → skipped(already_applied)；无归档 → skipped(no_patch)；
- 上下文注入：结构化回执 / 待 apply 行动项进 env + prompt，冲突显式告警；
- 端到端：cleanup 归档 dirty → 重建 worktree → 自动找回。
"""
import json
import os
import subprocess

import pytest

from src.domains.runtime.engine import repogit
from src.domains.runtime.engine import worktree_guard as wg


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


@pytest.fixture
def ws(tmp_path, monkeypatch):
    monkeypatch.setattr("src.kernel.config.WORKSPACE_DIR", str(tmp_path / "ws"))
    return str(tmp_path / "ws")


@pytest.fixture
def repo(git_src, ws, monkeypatch):
    rk = "gitcode:owner/repo"
    monkeypatch.setattr(repogit, "clone_url_for", lambda repo_key: str(git_src))
    return rk


def _wt(rk, num, agent="coding"):
    wt = repogit.ensure_issue_worktree(rk, agent, num)
    assert wt and os.path.isdir(wt)
    _git(["config", "user.email", "test@example.com"], wt)
    _git(["config", "user.name", "Test User"], wt)
    return wt


def _read(p):
    return open(p, encoding="utf-8").read()


def _archive_dirty(repo, num, content="dirty-change\n"):
    """制造 tracked dirty 改动并归档（产 dirty.patch + 重置记录）。"""
    wt = _wt(repo, num)
    with open(os.path.join(wt, "a.txt"), "w", encoding="utf-8") as f:
        f.write(content)
    res = wg.archive_worktree_before_reset(
        wt, repo, num, "coding", reason="task_terminal")
    assert res["ok"] is True, res
    rec = wg.load_reset_record(repo, num, "coding")
    assert rec and rec.get("dirty_patch") and os.path.isfile(rec["dirty_patch"])
    return wt, rec


# ===================== clean 命中 =====================

def test_reconcile_clean_auto_applies(repo):
    """回放红线提交后，dirty.patch 干净命中的自动 apply + clean 回执。"""
    wt, rec = _archive_dirty(repo, "5266")
    # 模拟红线回放把工作区恢复成基线内容（dirty 改动不在工作区）
    assert _git(["checkout", "--", "a.txt"], wt).returncode == 0
    assert _read(os.path.join(wt, "a.txt")) == "v1"

    receipt = wg.reconcile_archived_dirty_patch(wt, repo, "5266", "coding")
    assert receipt["status"] == "clean", receipt
    assert receipt["reason"] == "applied"
    assert receipt["patch_path"] == rec["dirty_patch"]
    assert receipt["file_count"] == 1
    assert receipt["files"] == ["a.txt"]
    assert _read(os.path.join(wt, "a.txt")) == "dirty-change\n"

    rec2 = wg.load_reset_record(repo, "5266", "coding")
    assert rec2["dirty_patch_reconcile"]["status"] == "clean"
    # 归档 manifest 同步可回溯
    manifest = os.path.join(os.path.dirname(rec["dirty_patch"]), wg.MANIFEST_NAME)
    assert json.load(open(manifest, encoding="utf-8"))["dirty_patch_reconcile"]["status"] == "clean"


# ===================== 冲突 =====================

def test_reconcile_conflict_keeps_scene(repo):
    """与红线提交冲突时保留 .rej 现场并产 conflict 回执（不静默丢弃）。"""
    wt, rec = _archive_dirty(repo, "5277")
    # 模拟红线回放后的基线内容与补丁上下文不一致 → 冲突
    with open(os.path.join(wt, "a.txt"), "w", encoding="utf-8") as f:
        f.write("redline-v2\n")

    receipt = wg.reconcile_archived_dirty_patch(wt, repo, "5277", "coding")
    assert receipt["status"] == "conflict", receipt
    assert "a.txt" in receipt["conflict_files"]
    assert os.path.isfile(os.path.join(wt, "a.txt.rej")), "冲突现场必须保留 .rej"
    assert _read(os.path.join(wt, "a.txt")) == "redline-v2\n", "不得覆盖红线内容"

    rec2 = wg.load_reset_record(repo, "5277", "coding")
    assert rec2["dirty_patch_reconcile"]["status"] == "conflict"
    assert "a.txt" in rec2["dirty_patch_reconcile"]["conflict_files"]


# ===================== 幂等 / 跳过 =====================

def test_reconcile_skips_when_already_applied(repo):
    wt, _ = _archive_dirty(repo, "5288")
    assert _git(["checkout", "--", "a.txt"], wt).returncode == 0
    first = wg.reconcile_archived_dirty_patch(wt, repo, "5288", "coding")
    assert first["status"] == "clean"
    # 二次对账：改动已在工作区 → 反向 check 命中 → skipped，不再重复 apply
    second = wg.reconcile_archived_dirty_patch(wt, repo, "5288", "coding")
    assert second["status"] == "skipped"
    assert second["reason"] == "already_applied"
    assert _read(os.path.join(wt, "a.txt")) == "dirty-change\n"


def test_reconcile_skips_without_archive(repo):
    wt = _wt(repo, "5299")
    receipt = wg.reconcile_archived_dirty_patch(wt, repo, "5299", "coding")
    assert receipt["status"] == "skipped"
    assert receipt["reason"] == "no_patch"


# ===================== 上下文注入 =====================

def test_inject_conflict_action_item(repo):
    """conflict 回执 → 结构化「待 apply」行动项 + 显式告警进 env/prompt。"""
    record = {
        "worktree_reset": True, "lost_commits": [], "unpushed_count": 0,
        "bundle_path": "/ws/x/worktree.bundle",
        "archived_at": "2026-12-01T10:00:00+00:00", "reset_reason": "task_terminal",
        "dirty_patch_reconcile": {
            "status": "conflict", "reason": "apply_conflict",
            "patch_path": "/ws/x/dirty.patch", "file_count": 2,
            "files": ["a.txt", "b.txt"], "conflict_files": ["a.txt"],
        },
    }
    assert wg._atomic_json_write(wg.reset_record_path(repo, "5300", "coding"), record)
    env, prompt = {}, "BASE"
    p2, injected = wg.inject_reset_context(
        {"repo_key": repo, "agent_type": "coding", "issue_id": "#5300"}, env, prompt)
    assert injected is True
    assert "CONFLICT" in p2 and "a.txt" in p2
    action = json.loads(env["GRAPE_WORKTREE_DIRTY_PATCH_ACTION"])
    assert action["action"] == "apply_dirty_patch"
    assert action["file_count"] == 2
    assert action["patch_path"] == "/ws/x/dirty.patch"
    assert json.loads(env["GRAPE_WORKTREE_DIRTY_PATCH_INFO"])["status"] == "conflict"


def test_inject_clean_receipt(repo):
    record = {
        "worktree_reset": True, "lost_commits": [], "unpushed_count": 0,
        "bundle_path": "/ws/x/worktree.bundle",
        "archived_at": "2026-12-01T10:00:00+00:00", "reset_reason": "task_terminal",
        "dirty_patch_reconcile": {
            "status": "clean", "reason": "applied",
            "patch_path": "/ws/x/dirty.patch", "file_count": 1, "files": ["a.txt"],
        },
    }
    assert wg._atomic_json_write(wg.reset_record_path(repo, "5301", "coding"), record)
    env, prompt = {}, "BASE"
    p2, injected = wg.inject_reset_context(
        {"repo_key": repo, "agent_type": "coding", "issue_id": "#5301"}, env, prompt)
    assert injected is True and "auto-applied" in p2
    assert json.loads(env["GRAPE_WORKTREE_DIRTY_PATCH_ACTION"])["status"] == "clean"


# ===================== 端到端：cleanup 归档 → 重建自动找回 =====================

def test_ensure_worktree_auto_reconciles_dirty_after_reset(repo):
    wt = _wt(repo, "5302")
    with open(os.path.join(wt, "a.txt"), "w", encoding="utf-8") as f:
        f.write("dirty-e2e\n")
    assert repogit.cleanup_issue_worktree(repo, "coding", "5302") is True
    rec = wg.load_reset_record(repo, "5302", "coding")
    assert rec and os.path.isfile(rec["dirty_patch"])

    wt2 = repogit.ensure_issue_worktree(repo, "coding", "5302")
    assert wt2 and os.path.isdir(wt2)
    assert _read(os.path.join(wt2, "a.txt")) == "dirty-e2e\n", "重建后应自动回灌 dirty.patch"
    rec2 = wg.load_reset_record(repo, "5302", "coding")
    assert rec2["dirty_patch_reconcile"]["status"] == "clean"