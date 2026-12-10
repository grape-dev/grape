from __future__ import annotations

import logging

log = logging.getLogger(__name__)

_END_TURN_MARKERS = ("stopReason=end_turn", "stop_reason=end_turn", "end_turn")


def stream_ended_normally(cursor, task_id: str) -> bool:
    try:
        rows = cursor.execute(
            "SELECT type, content FROM task_messages WHERE task_id=? "
            "ORDER BY seq DESC, id DESC LIMIT 6",
            (task_id,)).fetchall()
    except Exception as e:  # noqa: BLE001
        log.debug(f"stream_ended_normally query failed for {task_id}: {e}")
        return False
    if not rows:
        return False
    # 不能只看最后一条：acp 在 step_finish 之后还会补一条 reasoning/text 收尾，
    # 于是「最后一条」常常不是 step_finish（实测 #148 reasoning / #147 step_finish）。
    # 正确口径：从新往旧找第一个 step_finish；若它带 end_turn，且它之后没有新步骤
    # 再开跑（step_start / tool_use），就判定这一轮正常结束。
    for idx, row in enumerate(rows):
        _type = str(row[0] or "").strip().lower()
        _content = str(row[1] or "")
        if _type in ("step_start", "tool_use") and idx < len(rows) - 1:
            if idx > 0:
                return False
        if _type in ("step_finish", "step_finished", "turn_finish"):
            if not any(m.lower() in _content.lower() for m in _END_TURN_MARKERS):
                return False
            newer = rows[:idx]
            for _nr in newer:
                if str(_nr[0] or "").strip().lower() in ("step_start", "tool_use"):
                    return False
            return True
    return False