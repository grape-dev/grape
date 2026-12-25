import json
import os
import subprocess
import time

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


def _wt(rk, num="7", agent="coding"):
    wt = repogit.ensure_issue_worktree(rk, agent, num)
    assert wt and os.path.isdir(wt)
    _git(["config", "user.email", "test@example.com"], wt)
    _git(["config", "user.name", "Test User"], wt)
    return wt


def _commit(wt, msg, *files):
    for rel, text in files:
        p = os.path.join(wt, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            f.write(text)
    _git(["add", "-A"], wt)
    r = _git(["commit", "-m", msg], wt)
    assert r.returncode == 0, r.stderr



def test_bundle_create_skipped_without_unpushed(repo):
    wt = _wt(repo, "101")
    target = os.path.join("/tmp", "should-not-exist-5517.bundle")
    if os.path.exists(target):
        os.unlink(target)
    ok, err, info = repogit.bundle_create(wt, target)
    assert ok is True, err
    assert info["status"] == "skipped"
    assert info["bytes"] == 0
    assert not os.path.exists(target)


def test_archive_skips_bundle_but_preserves_untracked(repo):
    wt = _wt(repo, "102")
    p = os.path.join(wt, "packages", "newpkg", "a.py")
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        f.write("impl\n")
    assert repogit.cleanup_issue_worktree(repo, "coding", "102") is True
    rec = wg.load_reset_record(repo, "102", "coding")
    assert rec and rec["worktree_reset"] is True
    assert rec["bundle"]["status"] == "skipped"
    assert rec["bundle"]["bytes"] == 0
    assert rec["bundle_path"] == "" and rec["bundle_size"] == 0
    snap = os.path.join(rec["archive_dir"], "untracked", "packages", "newpkg", "a.py")
    assert os.path.isfile(snap), "未跟踪内容仍必须快照保全"
    assert not any(n == wg.BUNDLE_NAME
                   for _r, _d, fs in os.walk(rec["archive_dir"]) for n in fs), \
        "skipped 归档不得残留 bundle 文件"
    total = sum(os.path.getsize(os.path.join(r, f))
                for r, _d, fs in os.walk(wg.reset_archive_root(repo)) for f in fs)
    assert total < 5 * 1024 * 1024, "无增量归档增量必须 < 5MB"


def test_incremental_bundle_restores_three_unpushed_commits(repo):
    wt = _wt(repo, "103")
    for i in range(3):
        _commit(wt, "unpushed %d" % i, ("f%d.txt" % i, "v%d\n" % i))
    lost = _git(["rev-parse", "HEAD"], wt).stdout.strip()

    ok, err, info = repogit.bundle_create(wt, os.path.join("/tmp", "inc-5517.bundle"))
    assert ok is True, err
    assert info["status"] == "created"
    assert info["mode"] == "incremental"
    assert info["unpushed"] == 3
    assert info["bytes"] > 0

    wt2 = repogit.ensure_issue_worktree(repo, "coding", "103b")
    assert wt2
    ok, err = repogit.fetch_from_bundle(wt2, os.path.join("/tmp", "inc-5517.bundle"))
    assert ok, err
    assert _git(["reset", "--hard", "FETCH_HEAD"], wt2).returncode == 0
    assert _git(["rev-parse", "HEAD"], wt2).stdout.strip() == lost
    for i in range(3):
        assert os.path.isfile(os.path.join(wt2, "f%d.txt" % i))


def test_bundle_create_falls_back_to_origin_default(repo):
    wt = _wt(repo, "104")
    _git(["config", "branch.feat/issue-104.remote", "no-such-remote"], wt)
    base = repogit.bundle_base_ref(wt)
    assert base and "main" in base, "应回落 origin 默认分支口径"
    _commit(wt, "unpushed work", ("x.txt", "v\n"))
    ok, err, info = repogit.bundle_create(wt, os.path.join("/tmp", "fb-5517.bundle"))
    assert ok is True, err
    assert info["status"] == "created" and info["mode"] == "incremental"


def test_bundle_create_full_fallback_without_any_base(repo):
    wt = _wt(repo, "105")
    base = repogit.repo_base_dir(repo)
    for ref in ("refs/remotes/origin/HEAD", "refs/remotes/origin/main",
                "refs/remotes/origin/master"):
        _git(["update-ref", "-d", ref], base)
    _commit(wt, "orphan work", ("y.txt", "v\n"))
    path = os.path.join("/tmp", "ff-5517.bundle")
    ok, err, info = repogit.bundle_create(wt, path)
    assert ok is True, err
    assert info["mode"] == "full-fallback"
    assert os.path.isfile(path) and info["bytes"] > 0


def test_archive_record_contains_bundle_info(repo):
    wt = _wt(repo, "106")
    _commit(wt, "unpushed work", ("z.txt", "v\n"))
    assert repogit.cleanup_issue_worktree(repo, "coding", "106") is True
    rec = wg.load_reset_record(repo, "106", "coding")
    assert rec["bundle"]["status"] == "created"
    assert rec["bundle"]["mode"] == "incremental"
    assert rec["bundle"]["bytes"] == os.path.getsize(rec["bundle_path"])
    assert os.path.isfile(os.path.join(rec["archive_dir"], wg.MANIFEST_NAME))



def _dirs(root):
    return [n for n in os.listdir(root) if os.path.isdir(os.path.join(root, n))]


def _mk_issue_dir(root, issue, size_bytes, age_days):
    d = os.path.join(root, issue)
    snap = os.path.join(d, "20261124T045905Z-1b625ca2")
    os.makedirs(snap)
    with open(os.path.join(snap, wg.BUNDLE_NAME), "wb") as f:
        f.truncate(size_bytes)
    stamp = time.time() - age_days * 86400
    os.utime(snap, (stamp, stamp))
    os.utime(os.path.join(snap, wg.BUNDLE_NAME), (stamp, stamp))
    return d


def test_archive_gc_lru_over_bytes_cap(tmp_path, monkeypatch):
    root = tmp_path / "archive"
    root.mkdir()
    _mk_issue_dir(str(root), "1", 3 * 1024 * 1024, 10)
    _mk_issue_dir(str(root), "2", 3 * 1024 * 1024, 8)
    _mk_issue_dir(str(root), "3", 3 * 1024 * 1024, 6)
    monkeypatch.setenv("GRAPE_ARCHIVE_MAX_BYTES", str(4 * 1024 * 1024))
    monkeypatch.setenv("GRAPE_ARCHIVE_MIN_AGE_DAYS", "3")
    stats = wg.archive_gc(str(root))
    assert stats["removed"] == 2, "最旧两个目录应被回收"
    assert sorted(_dirs(root)) == ["3"], "最新目录保留"
    assert stats["total_bytes"] <= 4 * 1024 * 1024


def test_archive_gc_ttl_reclaims_old_dirs(tmp_path, monkeypatch):
    root = tmp_path / "archive"
    root.mkdir()
    _mk_issue_dir(str(root), "old", 1024, 40)
    _mk_issue_dir(str(root), "recent", 1024, 1)
    monkeypatch.setenv("GRAPE_ARCHIVE_MAX_BYTES", str(100 * 1024 ** 3))
    monkeypatch.setenv("GRAPE_ARCHIVE_MAX_AGE_DAYS", "30")
    monkeypatch.setenv("GRAPE_ARCHIVE_MIN_AGE_DAYS", "3")
    stats = wg.archive_gc(str(root))
    assert stats["removed"] == 1
    assert sorted(_dirs(root)) == ["recent"], "超龄回收、3 天内保留"


def test_archive_gc_protects_recent_even_over_cap(tmp_path, monkeypatch):
    root = tmp_path / "archive"
    root.mkdir()
    _mk_issue_dir(str(root), "fresh", 10 * 1024 * 1024, 0)
    monkeypatch.setenv("GRAPE_ARCHIVE_MAX_BYTES", "1024")
    monkeypatch.setenv("GRAPE_ARCHIVE_MIN_AGE_DAYS", "3")
    stats = wg.archive_gc(str(root))
    assert stats["removed"] == 0
    assert _dirs(root) == ["fresh"]


def test_archive_gc_idempotent_rerun(tmp_path, monkeypatch):
    root = tmp_path / "archive"
    root.mkdir()
    _mk_issue_dir(str(root), "1", 3 * 1024 * 1024, 10)
    _mk_issue_dir(str(root), "2", 3 * 1024 * 1024, 6)
    monkeypatch.setenv("GRAPE_ARCHIVE_MAX_BYTES", str(4 * 1024 * 1024))
    monkeypatch.setenv("GRAPE_ARCHIVE_MIN_AGE_DAYS", "3")
    s1 = wg.archive_gc(str(root))
    s2 = wg.archive_gc(str(root))
    assert s1["removed"] == 1 and s2["removed"] == 0
    assert sorted(_dirs(root)) == ["2"]


def test_archive_gc_unconfigured_thresholds_skip_deletion(tmp_path, monkeypatch):
    root = tmp_path / "archive"
    root.mkdir()
    _mk_issue_dir(str(root), "old", 1024, 40)
    _mk_issue_dir(str(root), "fresh", 1024, 1)
    for key in ("GRAPE_ARCHIVE_MAX_BYTES", "GRAPE_ARCHIVE_MAX_AGE_DAYS",
                "GRAPE_ARCHIVE_MIN_AGE_DAYS"):
        monkeypatch.delenv(key, raising=False)
    stats = wg.archive_gc(str(root))
    assert stats["removed"] == 0
    assert sorted(_dirs(root)) == ["fresh", "old"]
    assert wg._archive_gc_limits() == (None, None, None)

    monkeypatch.setenv("GRAPE_ARCHIVE_MAX_BYTES", "not-a-number")
    monkeypatch.setenv("GRAPE_ARCHIVE_MAX_AGE_DAYS", "also-bad")
    assert wg._archive_gc_limits() == (None, None, None)
    monkeypatch.setenv("GRAPE_ARCHIVE_MAX_BYTES", "1")
    stats = wg.archive_gc(str(root))
    assert stats["removed"] == 0, "缺少保留窗口配置时不得执行删除"


def test_archive_gc_ttl_remove_failure_not_counted(tmp_path, monkeypatch):
    from src.domains.runtime.engine import archive_gc as archive_gc_mod
    root = tmp_path / "archive"
    root.mkdir()
    _mk_issue_dir(str(root), "old", 1024, 40)
    monkeypatch.setenv("GRAPE_ARCHIVE_MAX_AGE_DAYS", "30")
    monkeypatch.setenv("GRAPE_ARCHIVE_MIN_AGE_DAYS", "3")
    warnings = []

    def _boom(path):
        raise OSError("disk busy")
    monkeypatch.setattr(archive_gc_mod.shutil, "rmtree", _boom)
    monkeypatch.setattr(archive_gc_mod, "log", type(
        "L", (), {"warning": lambda self, msg: warnings.append(msg),
                  "info": lambda self, msg: None})())
    stats = wg.archive_gc(str(root))
    assert stats["removed"] == 0 and stats["bytes_freed"] == 0
    assert _dirs(root) == ["old"]
    assert warnings and "remove failed" in warnings[0]


def test_cleanup_sweep_mounts_archive_gc(ws, monkeypatch):
    from src.domains.runtime.engine import cleanup
    for issue in ("1", "2"):
        _mk_issue_dir(os.path.join(ws, "gitcode", "owner", "repo", ".grape",
                                    "archive"), issue, 1024, 40)
    called = []

    def _fake(root, now=None):
        called.append(root)
        return {"removed": 1, "bytes_freed": 1024, "total_bytes": 0, "protected": 0}
    monkeypatch.setattr(wg, "archive_gc", _fake)
    cleaned, failed = cleanup._archive_gc_retention(workspace=ws)
    assert cleaned == 1 and failed == 0
    assert called == [os.path.join(ws, "gitcode", "owner", "repo", ".grape",
                                   "archive")], "每仓 archive root 恰调用一次"



def test_archive_bytes_metric_reported(repo, monkeypatch):
    from src.domains.runtime.engine import archive_gc as archive_gc_mod
    seen = []

    class _G:
        def labels(self, **kw):
            seen.append(kw)
            return self

        def set(self, v):
            seen[-1]["value"] = v
    monkeypatch.setattr(archive_gc_mod, "_archive_bytes_gauge", _G())
    wg.report_archive_bytes("gitcode:owner/repo", "107", "skipped", 0)
    wg.report_archive_bytes("gitcode:owner/repo", "108", "created", 12345)
    assert seen[0] == {"repo": "gitcode:owner/repo", "issue": "107",
                       "status": "skipped", "value": 0}
    assert seen[1]["value"] == 12345


def test_archive_flow_reports_metric(repo, monkeypatch):
    seen = []
    real = wg.report_archive_bytes

    def _spy(rk, num, status, size):
        seen.append((rk, str(num), status, size))
        return real(rk, num, status, size)
    monkeypatch.setattr(wg, "report_archive_bytes", _spy)
    wt = _wt(repo, "109")
    with open(os.path.join(wt, "n.txt"), "w", encoding="utf-8") as f:
        f.write("x\n")
    assert repogit.cleanup_issue_worktree(repo, "coding", "109") is True
    assert (repo, "109", "skipped", 0) in seen
    rec = wg.load_reset_record(repo, "109", "coding")
    assert rec["bundle"]["status"] == "skipped"


def test_latest_archived_bundle_skipped_record_does_not_restore_old_bundle(tmp_path, monkeypatch):
    from src.domains.runtime.engine import repogit
    from src.domains.runtime.engine import worktree_guard as wg

    archive_root = tmp_path / "archive"
    old_snap = archive_root / "issue" / "1" / "20260101T000000Z-old"
    old_snap.mkdir(parents=True)
    (old_snap / wg.BUNDLE_NAME).write_bytes(b"old bundle")

    monkeypatch.setattr(wg, "reset_archive_root", lambda repo_key: str(archive_root))
    monkeypatch.setattr(
        wg, "load_reset_record",
        lambda repo_key, issue_num, agent_type: {
            "bundle": {"status": "skipped", "bytes": 0},
            "bundle_path": "",
        })
    assert repogit.latest_archived_bundle("gitcode:owner/repo", "issue", "coding") == ""
