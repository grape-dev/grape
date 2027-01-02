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
    (src / "runbook.md").write_text("v1\n", encoding="utf-8")
    (src / "code.py").write_text("print(1)\n", encoding="utf-8")
    os.makedirs(str(src / "dist"))
    (src / "dist" / "out.js").write_text("compiled\n", encoding="utf-8")
    _git(["add", "-A"], str(src))
    _git(["commit", "-m", "init"], str(src))
    return src


@pytest.fixture(autouse=True)
def _patch(git_src, tmp_path, monkeypatch):
    monkeypatch.setattr("src.kernel.config.WORKSPACE_DIR", str(tmp_path / "ws"))
    monkeypatch.setattr(repogit, "clone_url_for", lambda repo_key: str(git_src))
    yield



@pytest.mark.parametrize("path,expected", [
    ("dist/app.js", True), ("build/x.js", True), ("node_modules/a/b.js", True),
    (".skills/coding/SKILL.md", True), (".project-info/x.md", True),
    ("skills/issue/runbook.md", False), ("src/api/main.py", False), ("README.md", False),
])
def test_is_artifact_path(path, expected):
    assert wg.is_artifact_path(path) is expected



def test_scan_staged_hard_hit(tmp_path):
    wt = tmp_path / "wt"
    _git(["clone", str(tmp_path / "src"), str(wt)], str(tmp_path))
    (wt / "runbook.md").write_text("a\n<<<<<<< HEAD\nx\n=======\ny\n>>>>>>> dev\n", encoding="utf-8")
    _git(["add", "-A"], str(wt))
    r = wg.scan_staged_files(str(wt))
    assert r["hard"] == {"runbook.md": 2}
    assert r["soft"] == {"runbook.md": 1}


def test_scan_staged_soft_only(tmp_path):
    wt = tmp_path / "wt"
    _git(["clone", str(tmp_path / "src"), str(wt)], str(tmp_path))
    (wt / "runbook.md").write_text("Title\n=======\n", encoding="utf-8")
    _git(["add", "-A"], str(wt))
    r = wg.scan_staged_files(str(wt))
    assert r["hard"] == {}
    assert r["soft"] == {"runbook.md": 1}


def test_scan_staged_clean_and_unstaged_ignored(tmp_path):
    wt = tmp_path / "wt"
    _git(["clone", str(tmp_path / "src"), str(wt)], str(tmp_path))
    (wt / "code.py").write_text("print(2)\n", encoding="utf-8")
    _git(["add", "code.py"], str(wt))
    (wt / "runbook.md").write_text("<<<<<<< HEAD\n", encoding="utf-8")
    r = wg.scan_staged_files(str(wt))
    assert r["hard"] == {} and r["soft"] == {}


def test_scan_staged_blob_not_disk_content(tmp_path):
    wt = tmp_path / "wt"
    _git(["clone", str(tmp_path / "src"), str(wt)], str(tmp_path))
    (wt / "code.py").write_text("print(2)\n", encoding="utf-8")
    _git(["add", "code.py"], str(wt))
    (wt / "code.py").write_text("<<<<<<< HEAD\nprint(2)\n=======\nprint(3)\n>>>>>>> dev\n", encoding="utf-8")
    r = wg.scan_staged_files(str(wt))
    assert r["hard"] == {} and r["soft"] == {}
    _git(["add", "code.py"], str(wt))
    r = wg.scan_staged_files(str(wt))
    assert r["hard"] == {"code.py": 2}


def test_scan_staged_unmerged_falls_back_to_disk(tmp_path):
    src = tmp_path / "src"
    _git(["checkout", "-b", "other", "HEAD"], str(src))
    (src / "code.py").write_text("print(99)\n", encoding="utf-8")
    _git(["commit", "-am", "other change"], str(src))
    _git(["checkout", "main"], str(src))
    (src / "code.py").write_text("print(2)\n", encoding="utf-8")
    _git(["commit", "-am", "main change"], str(src))
    wt = tmp_path / "wt"
    _git(["clone", str(src), str(wt)], str(tmp_path))
    _git(["-c", "user.email=test@example.com", "-c", "user.name=Test User",
          "merge", "origin/other"], str(wt))
    r = wg.scan_staged_files(str(wt))
    assert "code.py" in (r["hard"] or {})



def test_fidelity_detects_modify_and_remove(tmp_path):
    wt = tmp_path / "wt"
    _git(["clone", str(tmp_path / "src"), str(wt)], str(tmp_path))
    wg.save_baseline(str(wt))
    (wt / "runbook.md").write_text("damaged by cleanup\n", encoding="utf-8")
    os.remove(str(wt / "code.py"))
    (wt / "dist" / "out.js").write_text("regenerated\n", encoding="utf-8")
    r = wg.verify_fidelity(str(wt))
    assert r["modified"] == ["runbook.md"]
    assert r["removed"] == ["code.py"]


def test_fidelity_clean_when_unchanged(tmp_path):
    wt = tmp_path / "wt"
    _git(["clone", str(tmp_path / "src"), str(wt)], str(tmp_path))
    wg.save_baseline(str(wt))
    r = wg.verify_fidelity(str(wt))
    assert r["modified"] == [] and r["removed"] == []
    assert r["baseline_missing"] is False


def test_baseline_file_outside_worktree(tmp_path):
    wt = tmp_path / "wt"
    _git(["clone", str(tmp_path / "src"), str(wt)], str(tmp_path))
    snap = wg.save_baseline(str(wt))
    baseline_path = str(wt) + wg.BASELINE_SUFFIX
    assert os.path.isfile(baseline_path)
    assert os.path.dirname(baseline_path) == str(tmp_path)
    r = _git(["ls-files"], str(wt))
    assert ".fidelity.json" not in (r.stdout or "")
    assert "runbook.md" in snap and "dist/out.js" not in snap
    assert wg.load_baseline(str(wt)) == snap


def test_fidelity_without_baseline(tmp_path):
    wt = tmp_path / "wt"
    _git(["clone", str(tmp_path / "src"), str(wt)], str(tmp_path))
    r = wg.verify_fidelity(str(wt))
    assert r["baseline_missing"] is True



def test_ensure_issue_worktree_saves_baseline():
    wt = repogit.ensure_issue_worktree("gitcode:owner/repo", "qa", "5")
    assert wt
    baseline = wt + wg.BASELINE_SUFFIX
    assert os.path.isfile(baseline)
    with open(baseline, encoding="utf-8") as f:
        snap = json.load(f)
    assert "runbook.md" in snap and "dist/out.js" not in snap


def test_ensure_issue_worktree_reuse_resets_baseline():
    wt = repogit.ensure_issue_worktree("gitcode:owner/repo", "qa", "5")
    assert os.path.isfile(wt + wg.BASELINE_SUFFIX)
    with open(os.path.join(wt, "code.py"), "w", encoding="utf-8") as f:
        f.write("changed\n")
    assert wg.verify_fidelity(wt)["modified"] == ["code.py"]
    wt2 = repogit.ensure_issue_worktree("gitcode:owner/repo", "qa", "5")
    assert wt2 == wt
    assert wg.verify_fidelity(wt)["modified"] == []


@pytest.mark.parametrize("path,expected", [
    (".venv/bin/python", True),
    (".venv/lib/python3.12/site-packages/x.py", True),
    ("node_modules/react/index.js", True),
    ("app/__pycache__/m.cpython-312.pyc", True),
    ("dist/app.js", True),
    ("src/app.py", False),
    ("new_notes.txt", False),
])
def test_snapshot_excludes_rebuildable_dirs(path, expected):
    assert wg._is_snapshot_excluded(path) is expected


def test_snapshot_untracked_skips_venv_without_marking_incomplete(tmp_path):
    wt = tmp_path / "wt"
    os.makedirs(wt / ".venv" / "bin")
    (wt / ".venv" / "bin" / "python").write_text("bin\n", encoding="utf-8")
    (wt / "notes.txt").write_text("hello\n", encoding="utf-8")
    arc = tmp_path / "archive" / "20261124T000000Z-abcdef01"

    copied, skipped, excluded = wg._snapshot_untracked(
        str(wt), str(arc), [".venv/bin/python", "notes.txt"])

    assert copied == ["notes.txt"]
    assert skipped == []
    assert excluded == [".venv/bin/python"]
    assert (arc / "untracked" / "notes.txt").is_file()
    assert not (arc / "untracked" / ".venv").exists()
    rec = wg._build_reset_record(
        {"lost_commits": 0, "unpushed_count": 0, "dirty": [], "untracked": ["notes.txt"],
         "branch": "main", "head": "abc", "compare_ref": "origin/main"},
        "gitcode:o/r", 1, "coding", "", "", copied, skipped, "2026-11-24T00:00:00Z",
        "reset", "t_x", snap_excluded=excluded)
    assert rec["untracked_excluded"] == [".venv/bin/python"]
    assert rec["archive_complete"] is True


def test_prune_archive_snapshots_keeps_newest(tmp_path, monkeypatch):
    parent = tmp_path / "issues" / "93"
    parent.mkdir(parents=True)
    for name in ("20261119T000000Z-aaaaaaa1", "20261120T000000Z-bbbbbbb2",
                 "20261121T000000Z-ccccccc3"):
        (parent / name).mkdir()
    (parent / "worktree.bundle").write_text("x", encoding="utf-8")
    monkeypatch.setenv("GRAPE_WORKTREE_ARCHIVE_KEEP", "2")

    assert wg._prune_archive_snapshots(str(parent)) == 1
    assert sorted(p.name for p in parent.iterdir()) == [
        "20261120T000000Z-bbbbbbb2", "20261121T000000Z-ccccccc3", "worktree.bundle"]

def _init_repo(path):
    os.makedirs(path, exist_ok=True)
    _git(["init", "-b", "main"], str(path))
    _git(["config", "user.email", "test@example.com"], str(path))
    _git(["config", "user.name", "Test User"], str(path))
    (path / "app.py").write_text("print(1)\n", encoding="utf-8")
    _git(["add", "-A"], str(path))
    _git(["commit", "-m", "init"], str(path))
    return path


def test_overflow_is_computed_after_excluding_rebuildable_dirs(tmp_path):
    wt = _init_repo(tmp_path / "wt")
    venv = wt / ".venv" / "lib"
    venv.mkdir(parents=True)
    for i in range(2100):
        (venv / f"m{i}.py").write_text("x\n", encoding="utf-8")
    (wt / "notes.txt").write_text("hello\n", encoding="utf-8")

    risk = wg.collect_reset_risk(str(wt))

    assert risk["untracked"] == ["notes.txt"]
    assert risk["untracked_overflow"] == 0
    assert risk["untracked_count"] == 1
    assert risk["untracked_excluded_count"] >= 2100


def test_incomplete_archive_is_discarded_and_old_snapshots_pruned(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone

    parent = tmp_path / "issues" / "7"
    parent.mkdir(parents=True)
    # 快照目录名里的时间戳会被 prune_archive_retention 的「年龄淘汰」按真实时间解析：
    # 写死 2026-11-xx 这类绝对日期会随当前日期漂移，迟早整批被判超龄删掉（本条就因此
    # 恒红）。改用相对今天的日期，让用例只依赖它真正要验证的「每 issue 份数保留」。
    now = datetime.now(timezone.utc)
    stamps = [(now - timedelta(days=d)).strftime("%Y%m%dT%H%M%SZ")
              for d in (4, 3, 2)]
    for stamp, suffix in zip(stamps, ("aaaaaaa1", "bbbbbbb2", "ccccccc3")):
        (parent / f"{stamp}-{suffix}").mkdir()
    monkeypatch.setenv("GRAPE_WORKTREE_ARCHIVE_KEEP", "2")
    # 年龄淘汰与份数淘汰是两条独立规则，本用例的断言（保留 2 份）只对份数规则有意义；
    # 关掉年龄档（<=0 关闭）以免快照日期与用例语义纠缠。
    monkeypatch.setenv("GRAPE_WORKTREE_ARCHIVE_KEEP_DAYS", "0")
    new_stamp = (now - timedelta(days=1)).strftime("%Y%m%dT%H%M%SZ")

    def _fake_impl(*a, **kw):
        new_dir = parent / f"{new_stamp}-ddddddd4"
        new_dir.mkdir()
        (new_dir / "worktree.bundle").write_text("x", encoding="utf-8")
        return {"ok": False, "error": "untracked snapshot incomplete",
                "archive_dir": str(new_dir), "archived": True}

    monkeypatch.setattr(wg, "_archive_worktree_before_reset_impl", _fake_impl)
    res = wg.archive_worktree_before_reset(str(tmp_path), "gitcode:o/r", 7, "coding")

    assert res["ok"] is False
    assert res["archive_dir"] == ""
    assert not (parent / f"{new_stamp}-ddddddd4").exists()
    assert res["pruned"] >= 1
    assert len([d for d in parent.iterdir() if d.is_dir()]) == 2


# ===================== Issue #7091：归档快照标识与取证 =====================

def test_archive_records_snapshot_id_and_evidence(tmp_path):
    """重置前归档必须给出可恢复的快照标识，取证按 (repo,issue,agent) 还原出同一位置。"""
    wt = _init_repo(tmp_path / "wt")
    (wt / "notes.txt").write_text("draft\n", encoding="utf-8")
    (wt / "app.py").write_text("print(2)\n", encoding="utf-8")

    res = wg.archive_worktree_before_reset(
        str(wt), "gitcode:issue7091-snap/r", 7091, "coding",
        reason="compensate_cancel")

    assert res["archived"] is True and res["ok"] is True, res
    sid = res["snapshot_id"]
    assert sid and sid == os.path.basename(res["archive_dir"])
    rec = json.load(open(res["record_path"], encoding="utf-8"))
    assert rec["snapshot_id"] == sid
    assert rec["archive_dir"] == res["archive_dir"]
    manifest = json.load(open(
        os.path.join(res["archive_dir"], wg.MANIFEST_NAME), encoding="utf-8"))
    assert manifest["snapshot_id"] == sid

    ev = wg.latest_worktree_archive_evidence(
        "gitcode:issue7091-snap/r", 7091, "coding", worktree=str(wt))
    assert ev["snapshot_id"] == sid
    assert ev["archive_path"] == res["archive_dir"]
    assert ev["worktree_preserved"] is True

    ev_gone = wg.latest_worktree_archive_evidence(
        "gitcode:issue7091-snap/r", 7091, "coding", worktree=str(tmp_path / "gone"))
    assert ev_gone["worktree_preserved"] is False
    assert ev_gone["snapshot_id"] == sid


def test_deferred_reset_evidence_marks_worktree_preserved(tmp_path):
    """推迟重置的工位仍保留原树，取证须显式标注 worktree 未被清空。"""
    wt = _init_repo(tmp_path / "wt")
    rec = wg.record_deferred_reset(
        str(wt), "gitcode:issue7091-defer/r", 7091, "coding",
        reason="task_terminal", active_sessions=["t_live"],
        trigger=wg.TRIGGER_SUCCESSOR_SESSION_TERMINAL)
    assert rec["ok"] is True, rec

    ev = wg.latest_worktree_archive_evidence(
        "gitcode:issue7091-defer/r", 7091, "coding", worktree=str(wt))
    assert ev["reset_deferred"] is True
    assert ev["worktree_preserved"] is True
    assert ev["reset_reason"] == "task_terminal"
    assert not ev.get("archive_path")


def test_evidence_drops_pruned_archive_path(tmp_path):
    """归档目录被保留策略删除后不得再返回该路径（否则等于虚构可恢复位置）。"""
    wt = _init_repo(tmp_path / "wt")
    (wt / "notes.txt").write_text("draft\n", encoding="utf-8")
    res = wg.archive_worktree_before_reset(
        str(wt), "gitcode:issue7091-prune/r", 7091, "coding",
        reason="compensate_cancel")
    assert res["archived"] is True, res

    import shutil
    shutil.rmtree(res["archive_dir"])

    ev = wg.latest_worktree_archive_evidence(
        "gitcode:issue7091-prune/r", 7091, "coding", worktree=str(tmp_path / "gone"))
    assert not ev.get("archive_path"), ev
    assert not ev.get("snapshot_id"), ev


def test_deferred_reset_evidence_is_pr_scoped(tmp_path):
    """推迟记录按 PR 维度隔离：PR 工位取证必须带同一 PR 才能读到自己的推迟事实。"""
    wt = _init_repo(tmp_path / "wt")
    rec = wg.record_deferred_reset(
        str(wt), "gitcode:issue7091-prdefer/r", 7091, "coding",
        reason="task_terminal", active_sessions=["t_live"], pr_number="42",
        trigger=wg.TRIGGER_SUCCESSOR_SESSION_TERMINAL)
    assert rec["ok"] is True, rec

    ev_pr = wg.latest_worktree_archive_evidence(
        "gitcode:issue7091-prdefer/r", 7091, "coding", pr_number="42",
        worktree=str(tmp_path / "gone"))
    assert ev_pr["reset_deferred"] is True, ev_pr
    assert ev_pr["worktree_preserved"] is False

    ev_no_pr = wg.latest_worktree_archive_evidence(
        "gitcode:issue7091-prdefer/r", 7091, "coding",
        worktree=str(tmp_path / "gone"))
    assert not ev_no_pr, ev_no_pr
