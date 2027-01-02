"""终态任务不得报告"工具执行中"（观测块自相矛盾）。

现象（私有化部署实测，取 ``GET /api/issues/4/pipeline`` 的 observability 块）：

    "status": "completed",
    "phase_chain": [..., {"phase": "tool_exec", "status": "completed"},
                    {"phase": "done", "status": "completed"}],
    "effective_progress": {"tool_in_flight": true, "tool_in_flight_sec": 1109,
                           "last_at": "2027-01-01T17:52:01Z"}

任务 18 分钟前就 `completed` 了，观测块却说"工具执行中 1109 秒"并在持续增长。

根因：`tool_in_flight` 完全由消息流推导 —— 倒着找第一条 tool 类消息，是
`tool_use` 就认为工具在途。引擎崩溃、结果消息缺失、流被截断都会留下没有配对
`tool_result` 的 `tool_use`，于是这个判定对**已结束的任务**永远为真。

危害不是"数字难看"：同一次响应里 `status=completed` 与 `tool_in_flight=true`
互相矛盾，面板让人去等一个永远不会来的结果；若据此做告警抑制，真正的停摆会被
"工具正在跑"永久掩盖。

本用例守住：终态任务的 `tool_in_flight` 必须为 False、`tool_in_flight_sec` 必须
为 None；运行态任务维持原行为（这是它存在的意义）。
"""

import time
from datetime import datetime, timedelta, timezone

import pytest

from src.domains.runtime.engine import stall_observe as so


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


def _dangling_tool_use_msgs(base_ts: float):
    """最后一类是 tool_use、且没有配对的 tool_result。"""
    return [
        {"seq": 1, "type": "text", "content": "开始", "created_at": _iso(base_ts)},
        {"seq": 2, "type": "tool_use", "tool": "bash", "created_at": _iso(base_ts + 1)},
        {"seq": 3, "type": "text", "content": "继续", "created_at": _iso(base_ts + 2)},
        {"seq": 4, "type": "tool_use", "tool": "bash", "created_at": _iso(base_ts + 3)},
    ]


def _snap(status, base_ts, now_epoch):
    return so.compute_progress_snapshot(
        {"id": "t_x", "status": status, "started_at": _iso(base_ts)},
        _dangling_tool_use_msgs(base_ts), None, now_epoch=now_epoch)


@pytest.mark.parametrize("status", ["completed", "failed", "cancelled", "timeout", ""])
def test_terminal_task_never_reports_tool_in_flight(status):
    base = time.time() - 3600
    ep = _snap(status, base, time.time())["effective_progress"]
    assert ep["tool_in_flight"] is False, (
        f"status={status!r} 已终态，却报告 tool_in_flight=true"
        f"（{ep['tool_in_flight_sec']}s）")
    assert ep["tool_in_flight_sec"] is None


@pytest.mark.parametrize("status", ["running", "pending_self_report"])
def test_running_task_still_reports_tool_in_flight(status):
    base = time.time() - 120
    ep = _snap(status, base, time.time())["effective_progress"]
    assert ep["tool_in_flight"] is True, (
        f"status={status!r} 仍在运行且最后一条是未配对的 tool_use，"
        f"应保留 tool_in_flight（这是长任务豁免的依据）")
    assert ep["tool_in_flight_sec"] is not None and ep["tool_in_flight_sec"] >= 0


def test_terminal_task_with_paired_tool_result_stays_clean():
    """对照：正常收尾的任务本来就没有在途工具，修复不能改变这一点。"""
    base = time.time() - 600
    msgs = [
        {"seq": 1, "type": "tool_use", "tool": "bash", "created_at": _iso(base)},
        {"seq": 2, "type": "tool_result", "tool": "bash", "created_at": _iso(base + 5)},
    ]
    snap = so.compute_progress_snapshot(
        {"id": "t_y", "status": "completed", "started_at": _iso(base)},
        msgs, None, now_epoch=time.time())
    assert snap["effective_progress"]["tool_in_flight"] is False
