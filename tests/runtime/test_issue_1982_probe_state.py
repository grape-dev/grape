import errno
import os
import sys
import uuid
from datetime import datetime, timezone
from unittest.mock import patch

import pytest

from probe_state_support import (
    STATE_COLUMNS_WITH_SPAWN,
    FakeRequest as _FakeRequest,
    cleanup as _cleanup,
    heartbeat as _heartbeat,
    insert_credential as _insert_credential,
    insert_runtime as _insert_runtime,
    state as _shared_state,
)


def _state(name, cid):
    return _shared_state(name, cid, STATE_COLUMNS_WITH_SPAWN)


def _spawn_failed_obs(name, i):
    return {name: {"status": "spawn_failed", "latency": 0.1,
                   "last_probe": f"2026-11-12T00:{i // 60:02d}:{i % 60:02d}+00:00",
                   "error": "OSError: [Errno 24] Too many open files"}}


def test_spawn_failed_not_counted_as_consecutive_failure():
    cid = _insert_credential()
    name = f"engine-1982-{uuid.uuid4().hex[:8]}"
    try:
        rid = _insert_runtime(cid, name, healthy=1, probe_fail_count=1)
        _heartbeat(_spawn_failed_obs(name, 0), [rid], cid)
        healthy, status, count, spawn_count, _err = _state(name, cid)
        assert status == "spawn_failed"
        assert count == 1, "spawn_failed 不计入探活连续失败（probe_fail_count 不动）"
        assert spawn_count == 1, "spawn_failed 独立计数 probe_spawn_fail_count 递增"
        assert healthy == 1, "首次 spawn_failed 不得触发引擎摘除"
    finally:
        _cleanup(cid)


def test_spawn_failed_below_threshold_keeps_healthy():
    from src.domains.runtime.routes.runtime import _PROBE_SPAWN_FAIL_TRIP
    cid = _insert_credential()
    name = f"engine-1982-{uuid.uuid4().hex[:8]}"
    try:
        rid = _insert_runtime(cid, name, healthy=1, probe_fail_count=0)
        for i in range(_PROBE_SPAWN_FAIL_TRIP - 1):
            _heartbeat(_spawn_failed_obs(name, i), [rid], cid)
        healthy, status, count, spawn_count, err = _state(name, cid)
        assert status == "spawn_failed"
        assert spawn_count == _PROBE_SPAWN_FAIL_TRIP - 1
        assert count == 0, "spawn_failed 不计入 probe_fail_count"
        assert healthy == 1, "阈值内不得降级摘除"
        assert "persistent resource exhaustion" not in (err or ""), "阈值内不附降级指引"
    finally:
        _cleanup(cid)


def test_spawn_failed_trip_degrades_and_appends_fix_hint():
    from src.domains.runtime.routes.runtime import _PROBE_SPAWN_FAIL_TRIP
    cid = _insert_credential()
    name = f"engine-1982-{uuid.uuid4().hex[:8]}"
    try:
        rid = _insert_runtime(cid, name, healthy=1, probe_fail_count=0)
        for i in range(_PROBE_SPAWN_FAIL_TRIP):
            _heartbeat(_spawn_failed_obs(name, i), [rid], cid)
        healthy, status, count, spawn_count, err = _state(name, cid)
        assert status == "spawn_failed"
        assert spawn_count == _PROBE_SPAWN_FAIL_TRIP
        assert healthy == 0, "连续 spawn_failed 达阈值必须降级，不能永远 healthy 接单"
        assert "persistent resource exhaustion" in (err or ""), "probe_error 须附修复指引"
        assert "LimitNOFILE" in (err or "") or "ulimit" in (err or "")
    finally:
        _cleanup(cid)


def test_ok_resets_spawn_fail_count_and_restores_healthy():
    from src.domains.runtime.routes.runtime import _PROBE_SPAWN_FAIL_TRIP
    cid = _insert_credential()
    name = f"engine-1982-{uuid.uuid4().hex[:8]}"
    try:
        rid = _insert_runtime(cid, name, healthy=1, probe_fail_count=0)
        for i in range(_PROBE_SPAWN_FAIL_TRIP):
            _heartbeat(_spawn_failed_obs(name, i), [rid], cid)
        assert _state(name, cid)[0] == 0
        _heartbeat({name: {"status": "ok", "latency": 1.0,
                           "last_probe": "2026-11-12T23:59:00+00:00", "error": ""}}, [rid], cid)
        healthy, status, count, spawn_count, err = _state(name, cid)
        assert status == "ok"
        assert healthy == 1, "ok 探活恢复 healthy"
        assert spawn_count == 0, "ok 探活清零 spawn_failed 独立计数"
        assert count == 0
        assert "persistent resource exhaustion" not in (err or ""), "恢复后不带降级指引"
    finally:
        _cleanup(cid)


def test_fail_breaks_spawn_failed_streak():
    cid = _insert_credential()
    name = f"engine-1982-{uuid.uuid4().hex[:8]}"
    try:
        rid = _insert_runtime(cid, name, healthy=1, probe_fail_count=0)
        for i in range(5):
            _heartbeat(_spawn_failed_obs(name, i), [rid], cid)
        assert _state(name, cid)[3] == 5
        _heartbeat({name: {"status": "fail", "latency": 2.0,
                           "last_probe": "2026-11-12T01:00:00+00:00",
                           "error": "ACP prompt no response"}}, [rid], cid)
        healthy, status, count, spawn_count, _err = _state(name, cid)
        assert status == "fail"
        assert count == 1, "fail 正常计入 probe_fail_count"
        assert spawn_count == 0, "fail 断开 spawn_failed 连败链"
    finally:
        _cleanup(cid)


def test_spawn_failed_replay_is_idempotent():
    cid = _insert_credential()
    name = f"engine-1982-{uuid.uuid4().hex[:8]}"
    try:
        rid = _insert_runtime(cid, name, healthy=1, probe_fail_count=0)
        obs = _spawn_failed_obs(name, 0)
        _heartbeat(obs, [rid], cid)
        _heartbeat(obs, [rid], cid)
        _heartbeat(obs, [rid], cid)
        healthy, status, count, spawn_count, _err = _state(name, cid)
        assert status == "spawn_failed"
        assert spawn_count == 1, "last_probe 重放不得重复计数"
        assert healthy == 1
    finally:
        _cleanup(cid)


def test_model_unreachable_counted_and_degrades_on_second():
    cid = _insert_credential()
    name = f"engine-1982-{uuid.uuid4().hex[:8]}"
    try:
        rid = _insert_runtime(cid, name, healthy=1, probe_fail_count=0)
        _heartbeat({name: {"status": "model_unreachable", "latency": 15.0,
                           "last_probe": "2026-11-11T00:10:00+00:00",
                           "error": "no JSON-RPC response"}}, [rid], cid)
        assert _state(name, cid)[2] == 1
        _heartbeat({name: {"status": "model_unreachable", "latency": 15.0,
                           "last_probe": "2026-11-11T00:20:00+00:00",
                           "error": "no JSON-RPC response"}}, [rid], cid)
        healthy, status, count, _spawn_count, _err = _state(name, cid)
        assert status == "model_unreachable"
        assert count == 2
        assert healthy == 0, "模型不可达连续 2 次应正常降级"
    finally:
        _cleanup(cid)


def test_hermes_probe_emfile_classified_as_spawn_failed():
    from src.domains.runtime.engine import agent as ra
    exc = OSError(errno.EMFILE, "Too many open files")
    with patch("src.domains.runtime.engine.agent._subprocess.Popen", side_effect=exc):
        res = ra._probe_hermes_acp("/bin/hermes")
    assert res["status"] == "spawn_failed", res
    assert "Errno 24" in res["error"] or "Too many open files" in res["error"]
