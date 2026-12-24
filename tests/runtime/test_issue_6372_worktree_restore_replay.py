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
    (src / "a.txt").write_text("v1\n", encoding="utf-8")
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


def _archive_with_untracked(repo, num, rel="pkg/new.py", content="impl\n"):
    wt = _wt(repo, num)
    with open(os.path.join(wt, "a.txt"), "w", encoding="utf-8") as f:
        f.write("dirty-change\n")
    dst = os.path.join(wt, rel)
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    with open(dst, "w", encoding="utf-8") as f:
        f.write(content)
    res = wg.archive_worktree_before_reset(
        wt, repo, num, "coding", reason="task_terminal")
    assert res["ok"] is True, res
    rec = wg.load_reset_record(repo, num, "coding")
    assert rec and rel in rec["untracked_snapshot"], rec
    return wt, rec



def test_untracked_restored_after_rebuild(repo):
    wt, rec = _archive_with_untracked(repo, "6372a")
    target = os.path.join(wt, "pkg/new.py")
    os.remove(target)
    assert _git(["checkout", "--", "a.txt"], wt).returncode == 0

    receipt = wg.reconcile_archived_untracked(wt, repo, "6372a", "coding")
    assert receipt["status"] == "restored", receipt
    assert "pkg/new.py" in receipt["restored"]
    assert _read(target) == "impl\n"

    rec2 = wg.load_reset_record(repo, "6372a", "coding")
    assert rec2["untracked_reconcile"]["status"] == "restored"
    assert "pkg/new.py" in rec2["untracked_reconcile"]["restored"]
    manifest = os.path.join(os.path.dirname(rec["bundle_path"]), wg.MANIFEST_NAME)
    assert (json.load(open(manifest, encoding="utf-8"))
            ["untracked_reconcile"]["status"] == "restored")


def test_untracked_conflict_keeps_current(repo):
    wt, _ = _archive_with_untracked(repo, "6372b", content="archived\n")
    target = os.path.join(wt, "pkg/new.py")
    with open(target, "w", encoding="utf-8") as f:
        f.write("current\n")

    receipt = wg.reconcile_archived_untracked(wt, repo, "6372b", "coding")
    assert receipt["status"] == "conflict", receipt
    assert "pkg/new.py" in receipt["conflict_files"]
    assert _read(target) == "current\n", "冲突时不得覆盖当前状态"
    rec2 = wg.load_reset_record(repo, "6372b", "coding")
    assert "pkg/new.py" in rec2["untracked_reconcile"]["conflict_files"]


def test_untracked_already_present_is_idempotent(repo):
    wt, _ = _archive_with_untracked(repo, "6372c")
    receipt = wg.reconcile_archived_untracked(wt, repo, "6372c", "coding")
    assert receipt["status"] == "skipped", receipt
    assert receipt["reason"] == "already_present"
    assert "pkg/new.py" in receipt["already_present"]



def test_verify_fails_when_snapshot_declared_but_clean(repo):
    wt, rec = _archive_with_untracked(repo, "6372d")
    assert _git(["checkout", "--", "a.txt"], wt).returncode == 0
    os.remove(os.path.join(wt, "pkg/new.py"))
    assert _git(["status", "--porcelain"], wt).stdout.strip() == ""

    verify = wg.verify_reset_restore(wt, repo, "6372d", "coding")
    assert verify["ok"] is False, verify
    assert verify["reason"] == "snapshot_declared_but_worktree_clean"
    steps = "\n".join(verify["recovery_steps"])
    assert rec["dirty_patch"] in steps
    assert os.path.join(os.path.dirname(rec["bundle_path"]), "untracked") in steps
    assert "status --porcelain" in steps

    rec2 = wg.load_reset_record(repo, "6372d", "coding")
    assert rec2["restore_verify"]["ok"] is False
    assert rec2["restore_verify"]["archive_dir"]


def test_verify_fails_when_declared_dirty_missing(repo):
    wt, _ = _archive_with_untracked(repo, "6372h")
    assert _git(["checkout", "--", "a.txt"], wt).returncode == 0
    assert os.path.isfile(os.path.join(wt, "pkg/new.py"))

    verify = wg.verify_reset_restore(wt, repo, "6372h", "coding")
    assert verify["ok"] is False, verify
    assert verify["reason"] == "declared_files_missing"
    assert "a.txt" in verify["declared_missing"]
    assert "pkg/new.py" not in verify["declared_missing"]


def test_verify_ok_without_snapshot(repo):
    wt = _wt(repo, "6372e")
    verify = wg.verify_reset_restore(wt, repo, "6372e", "coding")
    assert verify["ok"] is True
    assert verify["reason"] == "no_record"
    receipt = wg.reconcile_archived_worktree_changes(wt, repo, "6372e", "coding")
    assert receipt["dirty_patch"]["status"] == "skipped"
    assert receipt["untracked"]["status"] == "skipped"
    assert _git(["status", "--porcelain"], wt).stdout.strip() == ""



def test_inject_surfaces_untracked_and_verify_failure(repo):
    record = {
        "worktree_reset": True, "lost_commits": [], "unpushed_count": 0,
        "bundle_path": "/ws/x/worktree.bundle", "dirty": ["a.txt"],
        "untracked": ["pkg/new.py"],
        "untracked_snapshot": ["pkg/new.py"], "dirty_patch": "/ws/x/dirty.patch",
        "archived_at": "2026-12-01T10:00:00+00:00", "reset_reason": "task_terminal",
        "untracked_reconcile": {
            "status": "restored", "snapshot_dir": "/ws/x/untracked",
            "restored": ["pkg/new.py"], "already_present": [],
            "conflict_files": [], "missing": [],
        },
        "restore_verify": {
            "ok": False, "reason": "snapshot_declared_but_worktree_clean",
            "archive_dir": "/ws/x", "recovery_steps": [
                "git -C /wt apply --3way /ws/x/dirty.patch",
                "cp -a /ws/x/untracked/. /wt/",
                "git -C /wt status --porcelain"],
        },
    }
    assert wg._atomic_json_write(
        wg.reset_record_path(repo, "6372g", "coding"), record)
    env, prompt = {}, "BASE"
    p2, injected = wg.inject_reset_context(
        {"repo_key": repo, "agent_type": "coding", "issue_id": "#6372g"}, env, prompt)
    assert injected is True
    assert "untracked restore OK" in p2 and "pkg/new.py" in p2
    assert "RESTORE VERIFICATION FAILED" in p2
    assert "apply --3way /ws/x/dirty.patch" in p2
    assert json.loads(env["GRAPE_WORKTREE_RESTORE_VERIFY"])["ok"] is False
    full = json.loads(env["GRAPE_WORKTREE_RESET_INFO"])
    assert full["untracked_reconcile"]["status"] == "restored"
    assert full["restore_verify"]["ok"] is False



def _commit_a(wt, content, msg):
    with open(os.path.join(wt, "a.txt"), "w", encoding="utf-8") as f:
        f.write(content)
    assert _git(["add", "-A"], wt).returncode == 0
    assert _git(["commit", "-m", msg], wt).returncode == 0


def _archive_multiline_dirty(repo, num):
    wt = _wt(repo, num)
    _commit_a(wt, "one\ntwo\nthree\n", "baseline")
    with open(os.path.join(wt, "a.txt"), "w", encoding="utf-8") as f:
        f.write("ONE\ntwo\nthree\n")
    res = wg.archive_worktree_before_reset(
        wt, repo, num, "coding", reason="task_terminal")
    assert res["ok"] is True, res
    assert _git(["checkout", "--", "a.txt"], wt).returncode == 0
    return wt


def test_reconcile_3way_success_unstages(repo):
    wt = _archive_multiline_dirty(repo, "6373a")
    _commit_a(wt, "one\ntwo\nTHREE\n", "redline")

    receipt = wg.reconcile_archived_dirty_patch(wt, repo, "6373a", "coding")
    assert receipt["status"] == "clean", receipt
    assert receipt["reason"] == "applied_3way"
    assert _read(os.path.join(wt, "a.txt")) == "ONE\ntwo\nTHREE\n"
    status = _git(["status", "--porcelain"], wt).stdout
    assert " M a.txt" in status and "M  a.txt" not in status
    assert _git(["diff", "--name-only"], wt).stdout.strip() == "a.txt"


def test_reconcile_3way_conflict_keeps_worktree(repo):
    wt = _archive_multiline_dirty(repo, "6373b")
    _commit_a(wt, "RED\ntwo\nthree\n", "redline")

    receipt = wg.reconcile_archived_dirty_patch(wt, repo, "6373b", "coding")
    assert receipt["status"] == "conflict", receipt
    assert "a.txt" in receipt["conflict_files"]
    content = _read(os.path.join(wt, "a.txt"))
    assert content == "RED\ntwo\nthree\n", "冲突时保留当前状态，不得写入冲突标记"
    assert "<<<<<<<" not in content and ">>>>>>>" not in content
    status = _git(["status", "--porcelain"], wt).stdout
    assert "UU a.txt" not in status, "index 不得残留 UU 冲突项"
    assert os.path.isfile(os.path.join(wt, "a.txt.rej")), "冲突现场须保留 .rej"



def test_ensure_replays_dirty_and_untracked_after_reset(repo):
    wt = _wt(repo, "6372f")
    with open(os.path.join(wt, "a.txt"), "w", encoding="utf-8") as f:
        f.write("dirty-e2e\n")
    newf = os.path.join(wt, "pkg/new.py")
    os.makedirs(os.path.dirname(newf), exist_ok=True)
    with open(newf, "w", encoding="utf-8") as f:
        f.write("new-e2e\n")
    assert repogit.cleanup_issue_worktree(repo, "coding", "6372f") is True

    wt2 = repogit.ensure_issue_worktree(repo, "coding", "6372f")
    assert wt2 and os.path.isdir(wt2)
    assert _read(os.path.join(wt2, "a.txt")) == "dirty-e2e\n", "dirty.patch 应回放"
    assert _read(os.path.join(wt2, "pkg/new.py")) == "new-e2e\n", "untracked 应还原"

    status = _git(["status", "--porcelain", "-uall"], wt2).stdout
    assert "a.txt" in status and "pkg/new.py" in status

    combined = wg.load_reset_record(repo, "6372f", "coding")["restore_verify"]
    assert combined["ok"] is True
    assert combined["replay_ok"] is True
    assert combined["worktree_changes"] >= 2
    assert "a.txt" in combined["replayed_files"]
    assert "pkg/new.py" in combined["replayed_files"]
