"""Issue #7040 R3c：worker_package 缺口分类行为（kernel 侧用例落 tests/kernel）。"""
from __future__ import annotations

import src.kernel.worker_package as wp


def test_snapshot_dep_gaps_lists_each_side_once(monkeypatch, tmp_path):
    snap = tmp_path / "snap"
    shared = tmp_path / "shared"
    snap.mkdir()
    shared.mkdir()
    (snap / "foo-1.0-py3-none-any.whl").write_bytes(b"x")
    (shared / "foo-1.0-py3-none-any.whl").write_bytes(b"x")
    (shared / "bar-2.0-py3-none-any.whl").write_bytes(b"x")

    monkeypatch.setattr(wp, "WORKER_DEPS", ["foo>=1.0", "bar>=2.0"])

    lost, unavailable = wp._snapshot_dep_gaps(str(snap), str(shared), "3.12")

    assert lost == ["bar>=2.0"], "共享目录仍有、快照缺失 → lost"
    assert unavailable == []


def test_snapshot_dep_gaps_both_missing_is_unavailable(monkeypatch, tmp_path):
    snap = tmp_path / "snap"
    shared = tmp_path / "shared"
    snap.mkdir()
    shared.mkdir()
    (snap / "foo-1.0-py3-none-any.whl").write_bytes(b"x")
    (shared / "foo-1.0-py3-none-any.whl").write_bytes(b"x")

    monkeypatch.setattr(wp, "WORKER_DEPS", ["foo>=1.0", "bar>=2.0"])

    lost, unavailable = wp._snapshot_dep_gaps(str(snap), str(shared), "3.12")

    assert lost == []
    assert unavailable == ["bar>=2.0"]
