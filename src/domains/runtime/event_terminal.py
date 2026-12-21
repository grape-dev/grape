"""事件终态写入的统一口径：`status` 与 `completed_at` 同一条 UPDATE 落库。

Spec（Issue #2233）：事件进入终态时「状态与 completed_at 原子写入」，且存量回填的
终态集合只维护这里一处。不同写入点各自拼 status 字面量时，新终态类型（如 timeout）
会漏掉其中一处——`#1497` 补 timeout、`#2233` 复现的 admin-confirm 收敛漏 completed_at
都是这一类。单条写入仍走 `event_store.update_event_status` / `update_event_complete`；
按范围批量收敛的出口（issue 收口等）走本模块的 `finalize_events_terminal`。
"""
from src.kernel.time_utils import utc_now_iso


#: 终态 status 集合（completed_at 非空不变量适用，且回填迁移覆盖的范围）。
TERMINAL_EVENT_STATUSES = ("completed", "failed", "cancelled", "timeout")


def finalize_events_terminal(cursor, *, status: str, from_statuses,
                             now: str = "", seqs=None,
                             repo_key: str = "", issue_id: str = "") -> int:
    """把匹配 `status IN (from_statuses)` 的事件收敛为终态。

    调用方持有事务与锁（注入 cursor 时本函数不 commit），`status` 与 `completed_at`
    在同一条 UPDATE 内写入；已有非空 `completed_at` 保留原值。范围二选一：
    `seqs`（单行/序列集合）或 `repo_key + issue_id`（按需求批量收敛）。
    """
    if status not in TERMINAL_EVENT_STATUSES:
        raise ValueError(f"non-terminal event status: {status}")
    _now = now or utc_now_iso()
    if seqs is not None:
        _seqs = [int(s) for s in seqs]
        if not _seqs:
            return 0
        _seq_ph = ",".join("?" for _ in _seqs)
        _where = f"seq IN ({_seq_ph})"
        _params = (*_seqs,)
    elif repo_key and issue_id:
        _where = "repo_key=? AND issue_id=?"
        _params = (repo_key, issue_id)
    else:
        raise ValueError("finalize_events_terminal requires seqs or repo_key+issue_id")
    _status_ph = ",".join("?" for _ in from_statuses)
    cursor.execute(
        "UPDATE events SET status=?, "
        "completed_at=CASE WHEN completed_at IS NULL OR completed_at='' "
        "THEN ? ELSE completed_at END "
        f"WHERE {_where} AND status IN ({_status_ph})",
        (status, _now, *_params, *from_statuses))
    return cursor.rowcount if cursor.rowcount and cursor.rowcount > 0 else 0