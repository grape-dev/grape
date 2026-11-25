"""Issue #4374：bundle / 构建缓存保留上限与清理失败摘流。

只回收归档副本与可重建缓存；失败计数会经由 ``sweep_disk_retention_once`` 把本节点
置 ``cleanup_failed``，供 claim 守卫摘流。
"""
import os

import pytest


def _write(path, size):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(b"x" * size)


def _archive(workspace, issue="1"):
    return os.path.join(workspace, "gitcode", "o", "r", ".grape", "archive", issue)


def test_bundle_keep_prunes_oldest(tmp_path, monkeypatch):
    from src.domains.runtime.engine import cleanup

    issue_dir = _archive(str(tmp_path))
    for i in range(4):
        d = os.path.join(issue_dir, f"2026112{i}T000000Z-aaaa000{i}")
        _write(os.path.join(d, "worktree.bundle"), 100)
        os.utime(d, (1000 + i, 1000 + i))  # mtime 递增：i 越大越新
    monkeypatch.setenv("SWEEPER_BUNDLE_KEEP", "2")
    monkeypatch.setenv("SWEEPER_BUNDLE_MAX_BYTES", "1000000")

    cleaned, failed = cleanup._prune_bundle_retention(str(tmp_path))
    assert cleaned == 2 and failed == 0
    left = sorted(os.listdir(issue_dir))
    assert left == ["20261122T000000Z-aaaa0002", "20261123T000000Z-aaaa0003"]


def test_bundle_max_bytes_prunes_oldest_kept(tmp_path, monkeypatch):
    from src.domains.runtime.engine import cleanup

    issue_dir = _archive(str(tmp_path))
    for i in range(3):
        d = os.path.join(issue_dir, f"2026112{i}T000000Z-bbbb000{i}")
        _write(os.path.join(d, "worktree.bundle"), 500)
        os.utime(d, (1000 + i, 1000 + i))
    monkeypatch.setenv("SWEEPER_BUNDLE_KEEP", "10")
    monkeypatch.setenv("SWEEPER_BUNDLE_MAX_BYTES", "600")

    cleaned, failed = cleanup._prune_bundle_retention(str(tmp_path))
    assert failed == 0
    assert cleaned >= 2
    left = os.listdir(issue_dir)
    assert left == ["20261122T000000Z-bbbb0002"], "只保留最新一份直到低于上限"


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