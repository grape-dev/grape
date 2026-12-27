from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.domains.runtime.engine.scheduler import (
    _AUTOPILOT_EVENT_SEQ_BASE,
    _autopilot_event_seq,
)


def test_autopilot_event_seq_uses_isolated_high_namespace():
    assert _AUTOPILOT_EVENT_SEQ_BASE >= 900_000_000, (
        "autopilot event_seq 必须落在 900M+ 高位命名空间，避开真实 events 序号"
    )
    assert _autopilot_event_seq(0) == _AUTOPILOT_EVENT_SEQ_BASE
    assert _autopilot_event_seq(1) == _AUTOPILOT_EVENT_SEQ_BASE + 1
    assert _autopilot_event_seq(12345) == _AUTOPILOT_EVENT_SEQ_BASE + 12345


def test_autopilot_event_seq_is_strictly_increasing_and_nonzero():
    prev = 0
    for exec_id in (0, 1, 2, 99, 1000):
        seq = _autopilot_event_seq(exec_id)
        assert seq > 0
        assert seq > prev
        prev = seq

def test_scheduler_call_sites_use_isolated_event_seq():
    import inspect

    from src.domains.runtime.engine import scheduler

    src = inspect.getsource(scheduler)
    assert src.count("_autopilot_event_seq(exec_id)") >= 2, (
        "scheduler direct/remote 两个调用点必须都使用 _autopilot_event_seq(exec_id)"
    )
    assert "event_seq=exec_id" not in src, (
        "禁止把 autopilot event_seq 回退成裸 exec_id（会与真实 events 序号碰撞）"
    )
