"""Issue #4374：worker 心跳携带节点容量（可用字节/总量/inode）与落库语义。

覆盖：
1. ``disk_capacity_snapshot`` 返回字节/inode 绝对值（POSIX），路径不存在回退祖先；
2. ``_collect_worker_metrics`` 结果包含 4 个容量键（随心跳 payload 上报）；
3. 心跳只更新真的上报了的容量列 —— 最小在线态心跳不得把已有真实值刷成 0；
4. 显式上报 0 字节可用必须落库（盘满节点是最需要观测的场景）。
"""
import asyncio
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.kernel.session_manager import db, db_lock
import probe_state_support as pss


def _beat(cid, **metrics):
    from src.domains.runtime.routes.runtime import runtime_heartbeat, HeartbeatBody
    body = HeartbeatBody(**metrics)
    return asyncio.run(runtime_heartbeat(body, pss.FakeRequest(), credential_id=cid))


def _disk(cid):
    with db_lock:
        row = db.cursor().execute(
            "SELECT disk_avail_bytes, disk_total_bytes, disk_inode_avail,"
            " disk_inode_total, disk_reported_at FROM runtime_credentials WHERE id=?",
            (cid,)).fetchone()
    return tuple(row) if row else None


@pytest.fixture()
def cid():
    _cid = pss.insert_credential("diskcap")
    yield _cid
    pss.cleanup(_cid)


def test_snapshot_reports_bytes_and_inodes(tmp_path):
    from src.domains.runtime.engine.metrics_collect import disk_capacity_snapshot

    snap = disk_capacity_snapshot(str(tmp_path))
    assert snap["disk_total_bytes"] and snap["disk_total_bytes"] > 0
    assert snap["disk_avail_bytes"] is not None
    assert snap["disk_avail_bytes"] >= 0
    assert snap["disk_inode_total"] is not None and snap["disk_inode_total"] > 0
    assert snap["disk_inode_avail"] is not None


def test_snapshot_missing_path_falls_back(tmp_path):
    from src.domains.runtime.engine.metrics_collect import disk_capacity_snapshot

    snap = disk_capacity_snapshot(str(tmp_path / "does" / "not" / "exist"))
    assert snap["disk_total_bytes"] and snap["disk_total_bytes"] > 0


def test_collect_worker_metrics_includes_capacity_keys():
    from src.domains.runtime.engine.agent import _collect_worker_metrics
    from src.domains.runtime.engine.metrics_collect import _DISK_CAPACITY_KEYS

    metrics = _collect_worker_metrics()
    for key in _DISK_CAPACITY_KEYS:
        assert key in metrics, f"{key} 未随心跳上报（派发预检将永远 fail-open）"


def test_heartbeat_persists_capacity_and_zero_is_valid(cid):
    _beat(cid, disk_avail_bytes=0, disk_total_bytes=40 * 1024 ** 3,
          disk_inode_avail=1500000, disk_inode_total=1600000)
    saved = _disk(cid)
    assert saved[:4] == (0, 40 * 1024 ** 3, 1500000, 1600000)
    assert saved[4], "上报容量时必须写 disk_reported_at（陈旧判定基准）"


def test_minimal_heartbeat_does_not_overwrite_capacity(cid):
    _beat(cid, disk_avail_bytes=5 * 1024 ** 3, disk_total_bytes=40 * 1024 ** 3,
          disk_inode_avail=1000, disk_inode_total=2000)
    before = _disk(cid)
    _beat(cid)  # 最小在线态心跳（不带 metrics）
    after = _disk(cid)
    assert after[:4] == before[:4], "不带容量的心跳不得覆盖已有真实值"
    assert after[4] and after[4] >= before[4], "last disk report 时间仍可刷新"


def test_partial_capacity_only_updates_reported_columns(cid):
    _beat(cid, disk_avail_bytes=5 * 1024 ** 3, disk_total_bytes=40 * 1024 ** 3,
          disk_inode_avail=111, disk_inode_total=222)
    _beat(cid, disk_avail_bytes=3 * 1024 ** 3)
    saved = _disk(cid)
    assert saved[0] == 3 * 1024 ** 3
    assert saved[1] == 40 * 1024 ** 3
    assert saved[2] == 111 and saved[3] == 222