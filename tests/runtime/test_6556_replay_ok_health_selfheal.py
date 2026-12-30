"""Issue #6556：同一观测重放的 ok 上报要把健康位拉回，原因码不得与心跳事实矛盾。

覆盖两块（对应 Issue 验收清单）：
1. 写侧 `_heartbeat_impl`：`probe_status=ok` 的重放观测（上报 last_probe 与库内 probe_last
   同值）在健康位为 0 时把 `healthy` 置回 1 并清零 `probe_fail_count`/`probe_spawn_fail_count`
   （与主观测 ok 同口径，「连续 2 次 fail」不因自愈退化为 1 次）；`probe_ok_streak` 仍只由
   新观测 ok 分支推进。连续 2 次 fail 仍把 `healthy` 置 0（反证不回归）。
2. 读侧 `health_scorer`：心跳达标但健康位判否 → `probe_failed`；心跳超阈值
   → `heartbeat_expired`；真失联（status/记录缺失）→ `heartbeat_lost`。健康分
   口径不变（不可达仍强制 0）。
"""
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest

from src.domains.runtime.engine import health_scorer
from src.kernel.session_manager import db, db_lock
from probe_state_support import (
    cleanup,
    heartbeat,
    insert_credential,
    insert_runtime,
    state,
)

_STATE_COLUMNS = ("healthy", "probe_status", "probe_fail_count",
                  "probe_spawn_fail_count", "probe_ok_streak", "probe_last")


def _set_probe_state(cid, name, *, healthy, probe_fail_count, probe_last):
    """造态：把 healthy 压回陈旧 0（模拟长任务期间健康位卡住），probe_last 与后续上报同值。"""
    with db_lock:
        c = db.cursor()
        c.execute(
            "UPDATE agent_runtimes SET healthy=?, probe_fail_count=?, probe_status='ok', "
            "probe_last=? WHERE name=? AND credential_id=?",
            (healthy, probe_fail_count, probe_last, name, cid))
        db.commit()


def _observation(status, last_probe):
    return {"status": status, "latency": 0.2, "last_probe": last_probe,
            "error": "" if status == "ok" else "engine not ready"}


class TestReplayedOkObservationRestoresHealthy:
    """写侧：ok 重放自愈，失败阈值语义不变。"""

    def test_replayed_ok_observation_restores_healthy(self):
        cid = insert_credential("cred-6556")
        name = f"engine-6556-{uuid.uuid4().hex[:8]}"
        rid = insert_runtime(cid, name, healthy=0, probe_fail_count=2)
        last_probe = "2026-12-10T00:00:00+00:00"
        try:
            _set_probe_state(cid, name, healthy=0, probe_fail_count=2,
                             probe_last=last_probe)
            heartbeat({name: _observation("ok", last_probe)}, [rid], cid)
            healthy, probe_status, fail_count, spawn_fail_count, ok_streak, stored_last = state(
                name, cid, columns=_STATE_COLUMNS)
            assert healthy == 1, "同一观测重放的 ok 上报必须把健康位拉回（否则无自愈路径）"
            assert (fail_count, spawn_fail_count) == (0, 0), (
                "ok 重放与主观测 ok 同口径清零失败计数，否则自愈后单次 fail 即摘引擎")
            assert ok_streak == 0, "重放不是新探活，恢复计数只由新观测 ok 分支推进"
            assert (probe_status, stored_last) == ("ok", last_probe)
        finally:
            cleanup(cid)

    def test_single_fail_after_replayed_ok_keeps_healthy(self):
        """自愈后失败计数字段已归零，单次新 fail 不得越过「连续 2 次」阈值。"""
        cid = insert_credential("cred-6556")
        name = f"engine-6556-{uuid.uuid4().hex[:8]}"
        rid = insert_runtime(cid, name, healthy=0, probe_fail_count=2)
        last_probe = "2026-12-10T00:40:00+00:00"
        try:
            _set_probe_state(cid, name, healthy=0, probe_fail_count=2,
                             probe_last=last_probe)
            heartbeat({name: _observation("ok", last_probe)}, [rid], cid)
            heartbeat({name: _observation("fail", "2026-12-10T00:50:00+00:00")}, [rid], cid)
            healthy, _status, fail_count, _spawn, _streak, _last = state(
                name, cid, columns=_STATE_COLUMNS)
            assert (healthy, fail_count) == (1, 1), (
                "自愈后的第一条新 fail 只累计 1 次，阀值不应退化为单次即摘")
        finally:
            cleanup(cid)

    def test_two_distinct_fail_observations_still_clear_healthy(self):
        cid = insert_credential("cred-6556")
        name = f"engine-6556-{uuid.uuid4().hex[:8]}"
        rid = insert_runtime(cid, name, healthy=1, probe_fail_count=0)
        try:
            first = "2026-12-10T00:10:00+00:00"
            second = "2026-12-10T00:20:00+00:00"
            heartbeat({name: _observation("fail", first)}, [rid], cid)
            heartbeat({name: _observation("fail", second)}, [rid], cid)
            healthy, _status, fail_count, _spawn, _streak, _last = state(
                name, cid, columns=_STATE_COLUMNS)
            assert (healthy, fail_count) == (0, 2), "连续 2 次新失败观测仍须置 healthy=0"
            # 重放同一条失败观测：不升级健康位、不再累加计数
            heartbeat({name: _observation("fail", second)}, [rid], cid)
            healthy, _status, fail_count, _spawn, _streak, _last = state(
                name, cid, columns=_STATE_COLUMNS)
            assert (healthy, fail_count) == (0, 2), "失败重放不得把引擎判回健康"
        finally:
            cleanup(cid)

    def test_health_score_recovers_after_replayed_ok(self):
        """端到端：重放 ok 后心跳可达，健康分回到按成功率计算的值（total=0 → 100）。"""
        cid = insert_credential("cred-6556")
        name = f"engine-6556-{uuid.uuid4().hex[:8]}"
        rid = insert_runtime(cid, name, healthy=0, probe_fail_count=2)
        last_probe = "2026-12-10T00:30:00+00:00"
        try:
            _set_probe_state(cid, name, healthy=0, probe_fail_count=2,
                             probe_last=last_probe)
            heartbeat({name: _observation("ok", last_probe)}, [rid], cid)
            with patch.object(health_scorer, "_db", lambda: db), \
                 patch.object(health_scorer, "_lock", lambda: db_lock), \
                 patch.object(health_scorer, "_persist_score"):
                data = health_scorer._compute_and_persist(rid)
            assert data["heartbeat_alive"] is True
            assert data["health_score"] == 100
            assert data["health_abnormal"] is False
            assert data["health_reason"] == ""
        finally:
            cleanup(cid)


def _patch_runtime_row(row):
    """patch _db/_lock，使 _fetch_heartbeat 读到给定 agent_runtimes 行。"""
    mock_db = MagicMock()
    mock_cursor = MagicMock()
    mock_cursor.fetchone.return_value = row
    mock_db.return_value.cursor.return_value = mock_cursor
    mock_lock = MagicMock()
    mock_lock.return_value.__enter__ = MagicMock()
    mock_lock.return_value.__exit__ = MagicMock(return_value=False)
    return mock_db, mock_lock


def _empty_stats():
    return {"total": 0, "failed": 0, "completed": 0,
            "consecutive_failures": 0, "last_status": ""}


class TestUnreachableReasonCode:
    """读侧：心跳达标却被健康位判否 → probe_failed；过期 → heartbeat_expired；真失联才 heartbeat_lost。"""

    def _fetch(self, rid, row):
        mock_db, mock_lock = _patch_runtime_row(row)
        with patch.object(health_scorer, "_db", mock_db), \
             patch.object(health_scorer, "_lock", mock_lock):
            return health_scorer._fetch_heartbeat(rid)

    def _persist(self, rid, row):
        mock_db, mock_lock = _patch_runtime_row(row)
        with patch.object(health_scorer, "_db", mock_db), \
             patch.object(health_scorer, "_lock", mock_lock), \
             patch.object(health_scorer, "_fetch_task_stats", return_value=_empty_stats()), \
             patch.object(health_scorer, "_persist_score"):
            return health_scorer._compute_and_persist(rid)

    def test_fresh_heartbeat_with_stale_healthy_bit_is_probe_failed(self):
        fresh = datetime.now(timezone.utc).isoformat()
        row = (99, "online", fresh, 0, 1, "ok")
        # dev 分级词表（#7470/#6556）：心跳达标但健康位判否归 probe_failed，
        # 不误报 heartbeat_lost。
        assert self._fetch(6556001, row) == (False, "probe_failed")
        data = self._persist(6556001, row)
        assert data["heartbeat_alive"] is False
        assert data["health_score"] == 0, "健康分口径不变：不可达仍强制 0"
        assert data["health_abnormal"] is True
        assert data["health_reason"] == "probe_failed"

    def test_stale_heartbeat_is_heartbeat_expired(self):
        stale = (datetime.now(timezone.utc) - timedelta(seconds=600)).isoformat()
        row = (99, "online", stale, 0, 1, "ok")
        assert self._fetch(6556002, row) == (False, "heartbeat_expired")
        data = self._persist(6556002, row)
        assert data["health_reason"] == "heartbeat_expired"

    @pytest.mark.parametrize("reason,expected", [
        ("probe_failed", "probe_failed"),
        ("heartbeat_expired", "heartbeat_expired"),
        ("heartbeat_lost", "heartbeat_lost"),
        ("", "heartbeat_lost"),
    ])
    def test_derive_health_flag_uses_heartbeat_reason(self, reason, expected):
        flag = health_scorer._derive_health_flag({
            "heartbeat_alive": False, "heartbeat_reason": reason,
            "health_score": 0, "total_tasks": 0, "consecutive_failures": 0})
        assert flag == {"health_abnormal": True, "health_reason": expected}