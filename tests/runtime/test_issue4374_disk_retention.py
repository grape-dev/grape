"""Issue #4374：bundle / 构建缓存保留上限与清理失败摘流。

只回收归档副本与可重建缓存；失败计数会经由 ``sweep_disk_retention_once`` 把本节点
置 ``cleanup_failed``，供 claim 守卫摘流。

QA #2259 复审后的口径：
- 份数保留唯一来源 ``GRAPE_WORKTREE_ARCHIVE_KEEP``（canonical ``worktree_guard``），
  sweeper 不再有 ``SWEEPER_BUNDLE_KEEP``；
- sweeper 只删 ``_SNAPSHOT_NAME_RE`` 命中的时间戳目录；
- 全局字节上限保留「每 issue 最新一份」下限；
- 构建缓存回收根 = ``bun_cache_dir()``，不碰其父目录。
"""
import os

import pytest


def _write(path, size):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(b"x" * size)


def _archive(workspace, issue="1"):
    return os.path.join(workspace, "gitcode", "o", "r", ".grape", "archive", issue)


def _snapshot(issue_dir, name, size=100, mtime=None):
    d = os.path.join(issue_dir, name)
    _write(os.path.join(d, "worktree.bundle"), size)
    if mtime is not None:
        os.utime(d, (mtime, mtime))
    return d


def test_bundle_keep_uses_canonical_archive_keep(tmp_path, monkeypatch):
    from src.domains.runtime.engine import cleanup

    issue_dir = _archive(str(tmp_path))
    for i in range(4):
        _snapshot(issue_dir, f"2026112{i}T000000Z-aaaa000{i}", mtime=1000 + i)
    # 份数保留只认 canonical 开关；SWEEPER_BUNDLE_KEEP 已不存在（设了也不生效）
    monkeypatch.setenv("GRAPE_WORKTREE_ARCHIVE_KEEP", "2")
    monkeypatch.setenv("SWEEPER_BUNDLE_KEEP", "1")
    monkeypatch.setenv("SWEEPER_BUNDLE_MAX_BYTES", "1000000")

    cleaned, failed = cleanup._prune_bundle_retention(str(tmp_path))
    assert cleaned == 2 and failed == 0
    assert sorted(os.listdir(issue_dir)) == [
        "20261122T000000Z-aaaa0002", "20261123T000000Z-aaaa0003"]


def test_bundle_keep_never_deletes_non_snapshot_dirs(tmp_path, monkeypatch):
    from src.domains.runtime.engine import cleanup

    issue_dir = _archive(str(tmp_path))
    for i in range(3):
        _snapshot(issue_dir, f"2026112{i}T000000Z-bbbb000{i}", mtime=1000 + i)
    # 运维手工放在同层的目录 + reset 记录文件都不属于快照
    notes = os.path.join(issue_dir, "manual-notes")
    _write(os.path.join(notes, "readme.txt"), 10)
    _write(os.path.join(issue_dir, "reset-records.json"), 10)
    monkeypatch.setenv("GRAPE_WORKTREE_ARCHIVE_KEEP", "1")
    monkeypatch.setenv("SWEEPER_BUNDLE_MAX_BYTES", "1000000")

    cleaned, failed = cleanup._prune_bundle_retention(str(tmp_path))
    assert failed == 0 and cleaned == 2
    left = sorted(os.listdir(issue_dir))
    assert left == ["20261122T000000Z-bbbb0002", "manual-notes", "reset-records.json"]


def test_bundle_max_bytes_prunes_oldest_kept(tmp_path, monkeypatch):
    from src.domains.runtime.engine import cleanup

    issue_dir = _archive(str(tmp_path))
    for i in range(3):
        _snapshot(issue_dir, f"2026112{i}T000000Z-cccc000{i}", size=500, mtime=1000 + i)
    monkeypatch.setenv("GRAPE_WORKTREE_ARCHIVE_KEEP", "10")
    monkeypatch.setenv("SWEEPER_BUNDLE_MAX_BYTES", "600")

    cleaned, failed = cleanup._prune_bundle_retention(str(tmp_path))
    assert failed == 0
    assert cleaned >= 2
    assert os.listdir(issue_dir) == ["20261122T000000Z-cccc0002"], \
        "只保留最新一份直到低于上限"


def test_bundle_max_bytes_keeps_only_bundle_of_each_issue(tmp_path, monkeypatch):
    """磁盘压力下每 issue 的最新一份（唯一副本）不得被字节上限回收。"""
    from src.domains.runtime.engine import cleanup

    for issue in ("1", "2"):
        _snapshot(_archive(str(tmp_path), issue), "20261120T000000Z-dddd0001",
                  size=500, mtime=1000)
    monkeypatch.setenv("GRAPE_WORKTREE_ARCHIVE_KEEP", "10")
    monkeypatch.setenv("SWEEPER_BUNDLE_MAX_BYTES", "100")   # 远小于实际占用

    cleaned, failed = cleanup._prune_bundle_retention(str(tmp_path))
    assert (cleaned, failed) == (0, 0)
    assert sorted(os.listdir(_archive(str(tmp_path), "1"))) == ["20261120T000000Z-dddd0001"]
    assert sorted(os.listdir(_archive(str(tmp_path), "2"))) == ["20261120T000000Z-dddd0001"]


def test_bundle_max_bytes_floor_across_issues(tmp_path, monkeypatch):
    from src.domains.runtime.engine import cleanup

    busy = _archive(str(tmp_path), "1")
    for i in range(3):
        _snapshot(busy, f"2026112{i}T000000Z-eeee000{i}", size=500, mtime=1000 + i)
    _snapshot(_archive(str(tmp_path), "2"), "20261120T000000Z-eeee0009",
              size=500, mtime=900)
    monkeypatch.setenv("GRAPE_WORKTREE_ARCHIVE_KEEP", "10")
    monkeypatch.setenv("SWEEPER_BUNDLE_MAX_BYTES", "1200")   # 总量 2000

    cleaned, failed = cleanup._prune_bundle_retention(str(tmp_path))
    assert failed == 0 and cleaned == 2
    assert os.listdir(busy) == ["20261122T000000Z-eeee0002"]
    assert os.listdir(_archive(str(tmp_path), "2")) == ["20261120T000000Z-eeee0009"]


def test_build_cache_root_defaults_to_bun_cache_dir(tmp_path, monkeypatch):
    from src.domains.runtime.engine import cleanup
    from src.domains.runtime.engine import os_adapter

    bun = str(tmp_path / "grape" / "bun-compile")
    monkeypatch.delenv("SWEEPER_BUILD_CACHE_ROOT", raising=False)
    monkeypatch.setattr(os_adapter, "bun_cache_dir", lambda: bun)
    assert cleanup._build_cache_root() == bun


def test_build_cache_prune_never_reaches_parent_dir(tmp_path, monkeypatch):
    """回收根 = bun_cache_dir()：父目录下的其它 grape 缓存不受影响。"""
    from src.domains.runtime.engine import cleanup
    from src.domains.runtime.engine import os_adapter

    grape_cache = tmp_path / "grape"
    bun = grape_cache / "bun-compile"
    _write(str(grape_cache / "other-cache" / "keep.bin"), 500)
    for i in range(3):
        p = bun / f"entry-{i}"
        _write(str(p / "bin.js"), 500)
        os.utime(p, (1000 + i, 1000 + i))
    monkeypatch.delenv("SWEEPER_BUILD_CACHE_ROOT", raising=False)
    monkeypatch.setattr(os_adapter, "bun_cache_dir", lambda: str(bun))
    monkeypatch.setenv("SWEEPER_BUILD_CACHE_MAX_BYTES", "600")

    cleaned, failed = cleanup._prune_build_cache_retention()
    assert failed == 0 and cleaned == 2
    assert os.listdir(str(bun)) == ["entry-2"], "只回收 bun 缓存条目（最旧优先）"
    assert os.path.isdir(str(grape_cache / "other-cache")), "父目录其它缓存不得被删"


def test_build_cache_max_bytes_prunes_oldest(tmp_path, monkeypatch):
    from src.domains.runtime.engine import cleanup

    for i in range(3):
        p = tmp_path / f"cache-{i}"
        _write(str(p / "bin.js"), 500)
        os.utime(p, (1000 + i, 1000 + i))
    monkeypatch.setenv("SWEEPER_BUILD_CACHE_MAX_BYTES", "600")

    cleaned, failed = cleanup._prune_build_cache_retention(str(tmp_path))
    assert failed == 0 and cleaned >= 2
    assert os.listdir(tmp_path) == ["cache-2"]


def test_retention_failure_marks_cleanup_failed(monkeypatch):
    from src.domains.runtime.engine import cleanup

    marked = []
    monkeypatch.setattr(cleanup, "_prune_bundle_retention",
                        lambda *a, **k: (0, 1))
    monkeypatch.setattr(cleanup, "_prune_build_cache_retention",
                        lambda *a, **k: (0, 0))
    monkeypatch.setattr(cleanup, "_mark_local_disk_pressure",
                        lambda state: marked.append(state) or 1)

    res = cleanup.sweep_disk_retention_once()
    assert res["failed"] == 1 and res["state"] == "cleanup_failed"
    assert marked == ["cleanup_failed"]


def test_retention_success_clears_state(monkeypatch):
    from src.domains.runtime.engine import cleanup

    marked = []
    monkeypatch.setattr(cleanup, "_prune_bundle_retention",
                        lambda *a, **k: (2, 0))
    monkeypatch.setattr(cleanup, "_prune_build_cache_retention",
                        lambda *a, **k: (1, 0))
    monkeypatch.setattr(cleanup, "_mark_local_disk_pressure",
                        lambda state: marked.append(state) or 1)

    res = cleanup.sweep_disk_retention_once()
    assert res == {"cleaned": 3, "failed": 0, "state": ""}
    assert marked == [""]


def test_sweep_loop_runs_local_disk_retention_without_merge_lock(monkeypatch):
    """QA #2259 第四轮 R1 验收：未抢到集群锁也必须跑本机 retention + 摘流标记。

    ``SWEEPER_LOCK_MODE=own`` 下 ``grape:sweeper:merged`` 每轮只有一台节点持锁，
    非持锁节点若只在 ``sweep_once`` 里回收 bundle/构建缓存，本机频率降为 15min×N，
    ``cleanup_failed`` 摘流也只在轮到它持锁时才置位（同一教训见
    ``_sweep_local_tmp_once`` / Issue #4445）。
    """
    import asyncio

    from src.domains.runtime.engine import cleanup

    class _NoLock:
        def __init__(self, name):
            self.name = name

        def acquire(self):
            return False

        def release(self):  # pragma: no cover - 未持锁分支不得 release
            raise AssertionError("must not release a lock that was never acquired")

    pruned, marked = [], []

    class _Stop(Exception):
        pass

    async def _stop(_delay):
        raise _Stop()

    monkeypatch.setattr(cleanup, "_ReplicaLock", _NoLock)
    monkeypatch.setattr(cleanup, "_sweep_local_tmp_once", lambda *a, **k: 0)
    monkeypatch.setattr(cleanup, "_prune_bundle_retention",
                        lambda *a, **k: (pruned.append("bundle"), (1, 0))[1])
    monkeypatch.setattr(cleanup, "_prune_build_cache_retention",
                        lambda *a, **k: (pruned.append("build_cache"), (0, 1))[1])
    monkeypatch.setattr(cleanup, "_mark_local_disk_pressure",
                        lambda state: marked.append(state) or 1)
    monkeypatch.setattr(cleanup, "sweep_once",
                        lambda *a, **k: pytest.fail("未持锁分支不得跑集群级 sweep_once"))
    monkeypatch.setattr(cleanup, "_SWEEP_INTERVAL", 0)
    monkeypatch.setattr(asyncio, "sleep", _stop, raising=False)

    with pytest.raises(_Stop):
        asyncio.run(cleanup.sweep_loop())

    assert pruned == ["bundle", "build_cache"], "未持锁分支必须回收本机 bundle/构建缓存"
    assert marked == ["cleanup_failed"], "清理失败必须在本机摘流，与持锁与否无关"


def test_sweep_local_disk_once_swallows_errors(monkeypatch):
    """未持锁分支不能因本机回收异常打断 sweeper 循环。"""
    from src.domains.runtime.engine import cleanup

    def _boom():
        raise RuntimeError("disk read-only")

    monkeypatch.setattr(cleanup, "sweep_disk_retention_once", _boom)
    assert cleanup._sweep_local_disk_once() == {"cleaned": 0, "failed": 0, "state": ""}