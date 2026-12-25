"""Issue #5517：worktree 归档增量打包 + 仓库级 GC + 体积指标 测试。

覆盖 Spec 三档验收：
- 档 1：`bundle_create` 只打 `@{upstream}..HEAD`；无未推送提交不落 bundle
  （manifest 记 `bundle.status=skipped`）；upstream 缺失回落 origin 默认分支，
  再缺失回落全量（`mode=full-fallback`）；增量 bundle 在目标仓库可
  `fetch` + `reset --hard FETCH_HEAD` 完整还原。
- 档 2：`worktree_guard.archive_gc` 按 LRU 整 issue 目录回收——总量超
  `GRAPE_ARCHIVE_MAX_BYTES` 或目录超 `GRAPE_ARCHIVE_MAX_AGE_DAYS`，3 天内目录
  强制保留；幂等可重入；cleanup.sweep_disk_retention_once 挂载。
- 档 3：manifest 记 bundle 字节数/状态；`grape_worktree_archive_bytes`
  指标可按 repo/issue/status 查到。
"""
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


# ===================== 档 1：增量 bundle + skipped =====================

def test_bundle_create_skipped_without_unpushed(repo):
    """无未推送提交（HEAD==@{upstream}）→ 不落 bundle，status=skipped。"""
    wt = _wt(repo, "101")
    target = os.path.join("/tmp", "should-not-exist-5517.bundle")
    if os.path.exists(target):      # 清理上一轮残留（红阶段曾落盘）
        os.unlink(target)
    ok, err, info = repogit.bundle_create(wt, target)
    assert ok is True, err
    assert info["status"] == "skipped"
    assert info["bytes"] == 0
    assert not os.path.exists(target)


def test_archive_skips_bundle_but_preserves_untracked(repo):
    """untracked-only 风险：bundle skipped（<5MB 增量），未跟踪快照仍保全。"""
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
    """3 个未推送提交 → bundle 只含这 3 个；新仓 fetch+reset --hard 完整还原。"""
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

    # 恢复路径：基线重建的 worktree 上 fetch bundle + reset --hard FETCH_HEAD
    wt2 = repogit.ensure_issue_worktree(repo, "coding", "103b")
    assert wt2
    ok, err = repogit.fetch_from_bundle(wt2, os.path.join("/tmp", "inc-5517.bundle"))
    assert ok, err
    assert _git(["reset", "--hard", "FETCH_HEAD"], wt2).returncode == 0
    assert _git(["rev-parse", "HEAD"], wt2).stdout.strip() == lost
    for i in range(3):
        assert os.path.isfile(os.path.join(wt2, "f%d.txt" % i))


def test_bundle_create_falls_back_to_origin_default(repo):
    """upstream 缺失 → 回落 origin 默认分支口径（origin/HEAD → origin/main）。"""
    wt = _wt(repo, "104")
    # 断掉 @{upstream}（删分支 upstream 指向），保留 origin/main
    _git(["config", "branch.feat/issue-104.remote", "no-such-remote"], wt)
    base = repogit.bundle_base_ref(wt)
    assert base and "main" in base, "应回落 origin 默认分支口径"
    _commit(wt, "unpushed work", ("x.txt", "v\n"))
    ok, err, info = repogit.bundle_create(wt, os.path.join("/tmp", "fb-5517.bundle"))
    assert ok is True, err
    assert info["status"] == "created" and info["mode"] == "incremental"


def test_bundle_create_full_fallback_without_any_base(repo):
    """upstream 与 origin 基线 ref 全部缺失 → 回落全量 HEAD 并记 full-fallback。"""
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
    """归档记录 manifest 落 bundle {status, bytes, mode} 与 archive_dir。"""
    wt = _wt(repo, "106")
    _commit(wt, "unpushed work", ("z.txt", "v\n"))
    assert repogit.cleanup_issue_worktree(repo, "coding", "106") is True
    rec = wg.load_reset_record(repo, "106", "coding")
    assert rec["bundle"]["status"] == "created"
    assert rec["bundle"]["mode"] == "incremental"
    assert rec["bundle"]["bytes"] == os.path.getsize(rec["bundle_path"])
    assert os.path.isfile(os.path.join(rec["archive_dir"], wg.MANIFEST_NAME))


# ===================== 档 2：仓库级 GC（archive_gc） =====================

def _dirs(root):
    """archive root 下的 issue 目录名（滤掉 archive-gc.json 等 GC 记录文件）。"""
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
    """总量超上限 → 按 LRU（最旧优先）整 issue 目录回收到上限内。"""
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
    """目录超龄（>30 天）→ 即使未超总量也整目录回收；3 天内目录 0 删除。"""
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
    """3 天内目录强制保留：即使超上限也不删（取证窗口）。"""
    root = tmp_path / "archive"
    root.mkdir()
    _mk_issue_dir(str(root), "fresh", 10 * 1024 * 1024, 0)
    monkeypatch.setenv("GRAPE_ARCHIVE_MAX_BYTES", "1024")
    monkeypatch.setenv("GRAPE_ARCHIVE_MIN_AGE_DAYS", "3")
    stats = wg.archive_gc(str(root))
    assert stats["removed"] == 0
    assert _dirs(root) == ["fresh"]


def test_archive_gc_idempotent_rerun(tmp_path, monkeypatch):
    """幂等可重入：重复执行第二轮 removed=0、目录状态不变。"""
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
    """未配置阈值时不写死默认值：不删除且 limits 为占位空值。"""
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
    """TTL 删除失败须告警且不得累加 removed/bytes_freed。"""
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
    """sweep_disk_retention_once 挂载 archive GC：按 archive root 去重逐仓调用。"""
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


# ===================== 档 3：指标 =====================

def test_archive_bytes_metric_reported(repo, monkeypatch):
    """grape_worktree_archive_bytes 按 repo/issue/status 上报字节数（skipped=0）。"""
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
    """归档流程（archive_worktree_before_reset）产出即上报指标。"""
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
    """当前归档 record 为 skipped 时不得回退扫描历史 bundle 目录。"""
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
