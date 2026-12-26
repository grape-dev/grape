import os
import sys
import uuid
from datetime import datetime, timezone

from probe_state_support import (
    FakeRequest as _FakeRequest,
    cleanup as _cleanup,
    heartbeat as _heartbeat,
    insert_credential as _insert_credential,
    insert_runtime as _insert_runtime,
    observation as _obs,
    state as _state,
)


class TestReapRestoreTiming:

    def test_single_failure_does_not_reap(self):
        cid = _insert_credential()
        name = f"engine-2791-{uuid.uuid4().hex[:8]}"
        try:
            rid = _insert_runtime(cid, name, healthy=1, probe_fail_count=0)
            _heartbeat(_obs(name, "fail", 1), [rid], cid)
            healthy, status, count, _err = _state(name, cid)
            assert status == "fail"
            assert count == 1, "首探窗口的第 1 次失败只计数，不应升级"
            assert healthy == 1, "偶发一次失败不得摘出（#1982）"
        finally:
            _cleanup(cid)

    def test_second_consecutive_failure_reaps(self):
        cid = _insert_credential()
        name = f"engine-2791-{uuid.uuid4().hex[:8]}"
        try:
            rid = _insert_runtime(cid, name, healthy=1, probe_fail_count=0)
            _heartbeat(_obs(name, "fail", 1), [rid], cid)
            _heartbeat(_obs(name, "fail", 2), [rid], cid)
            healthy, status, count, _err = _state(name, cid)
            assert count == 2
            assert status == "fail"
            assert healthy == 0, "连续第 2 次失败必须摘出（probe_fail_count>=2）"
        finally:
            _cleanup(cid)

    def test_one_ok_restores_immediately_even_inside_window(self):
        cid = _insert_credential()
        name = f"engine-2791-{uuid.uuid4().hex[:8]}"
        try:
            rid = _insert_runtime(cid, name, healthy=1, probe_fail_count=0)
            for _i in (1, 2):
                _heartbeat(_obs(name, "fail", _i), [rid], cid)
            assert _state(name, cid)[0] == 0, "前置：应已摘出"
            _heartbeat(_obs(name, "ok", 3), [rid], cid)
            healthy, status, count, err = _state(name, cid)
            assert status == "ok"
            assert healthy == 1, "一次 ok 必须恢复 healthy"
            assert count == 0, "ok 必须清零连续失败计数（下一轮重新计数）"
            assert not err, "恢复后不留错误文案"
        finally:
            _cleanup(cid)

    def test_replayed_same_observation_is_idempotent(self):
        cid = _insert_credential()
        name = f"engine-2791-{uuid.uuid4().hex[:8]}"
        try:
            rid = _insert_runtime(cid, name, healthy=1, probe_fail_count=0)
            same = _obs(name, "fail", 1)
            for _ in range(3):
                _heartbeat(same, [rid], cid)
            healthy, status, count, _err = _state(name, cid)
            assert count == 1, f"同一观测重放不得累加，实际 {count}"
            assert healthy == 1, "重放不得触发摘出"
        finally:
            _cleanup(cid)
