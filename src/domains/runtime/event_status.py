"""events 与 agent_tasks 状态读链的同源口径（Issue #6621）。

`issues detail.events[]` 与 `events detail` 读同一 `events` 行；`agent_tasks` 行可能晚于
事件行写回终态，两处若各自取值就会出现「一个 running、一个 completed」。这里集中定义
取值与溯源口径，两个出口都从这里组装，避免再次分叉。

`events.status` 是权威：任务行与它不一致时只通过 `status_conflict` 暴露，不覆盖展示状态。
"""
from __future__ import annotations

import re
from src.kernel.task_states import SLOT_OCCUPYING_TASK_STATUSES
from src.kernel.time_utils import normalize_event_time
from src.domains.runtime.event_terminal import TERMINAL_EVENT_STATUSES

EVENT_STATUS_SOURCE = "events.status"
TASK_STATUS_SOURCE = "agent_tasks.status"

# superseded 可重放（不是 completed_at 强制非空集合）：展示态仍按终态处理。
_TERMINAL_EVENT_STATUSES = frozenset({*TERMINAL_EVENT_STATUSES, "superseded"})
_TERMINAL_TASK_STATUSES = frozenset({"completed", "failed", "timeout_failed", "cancelled"})
# 已占槽的活动态：这些状态的「最近更新时刻」取 started_at，queued 取 created_at。
_SLOT_OCCUPYING_STATUSES = frozenset(SLOT_OCCUPYING_TASK_STATUSES)

# SQLite 单语句绑定变量上限默认 999：超长 seq 集合分片查询，避免一次 IN 撑爆；
# 分片仍按批一次查询，不是逐条 loop。
_SEQ_QUERY_BATCH = 500


def latest_task_status_map(cursor, seqs) -> dict:
    """按 event_seq 批量取最近一条 agent_tasks 的状态读时投影。

    返回 ``{seq: {"status", "created_at", "started_at", "completed_at"}}``。没有任务行的 seq
    不出现在结果里，调用方据此输出 ``task_status=null``——空串会被误当成无任务。
    """
    seq_list = list(dict.fromkeys(int(s) for s in seqs if s is not None))
    out: dict = {}
    for start in range(0, len(seq_list), _SEQ_QUERY_BATCH):
        batch = seq_list[start:start + _SEQ_QUERY_BATCH]
        placeholders = ",".join("?" * len(batch))
        cursor.execute(
            "SELECT event_seq, status, created_at, started_at, completed_at "
            f"FROM agent_tasks WHERE event_seq IN ({placeholders}) "
            "ORDER BY created_at DESC",
            tuple(batch))
        for row in cursor.fetchall() or []:
            _seq = row[0]
            if _seq in out:
                continue
            out[_seq] = {
                "status": row[1] or "",
                "created_at": row[2] or "",
                "started_at": row[3] or "",
                "completed_at": row[4] or "",
            }
    return out


def _event_status_updated_at(status, created_at, started_at, completed_at) -> str:
    if status in _TERMINAL_EVENT_STATUSES:
        return completed_at or started_at or created_at or ""
    if status == "running":
        return started_at or created_at or completed_at or ""
    return created_at or started_at or completed_at or ""


def _task_status_updated_at(status, created_at, started_at, completed_at) -> str:
    if status in _TERMINAL_TASK_STATUSES:
        return completed_at or started_at or created_at or ""
    if status in _SLOT_OCCUPYING_STATUSES:
        return started_at or created_at or completed_at or ""
    return created_at or started_at or completed_at or ""


# PR 订阅伪 id 的编号段：`pr_<num>` 或 `pr_<num>_<scene>`。scene 段可能含下划线，
# 只取首段编号用于前缀回退。
_PR_REF_RE = re.compile(r"^pr_(\d+)(?:_.*)?$")


def pr_task_like_pattern(pr_num: int) -> str:
    """SQL LIKE pattern for PR-scene task rows, ESCAPE '|' (Issue #7048).

    Single-source helper: ``#pr|_<num>|_%`` anchors the literal PR number so
    ``#pr_12_%`` does not wildcard-match ``#pr_123_*``.
    """
    return f"#pr|_{pr_num}|_%"


def latest_issue_task_status(cursor, repo_key, issue_ref):
    """按仓库 + Issue 编号取最近一条 agent_tasks 状态读时投影。

    Issue #7048：`issues status get` 在缺台账行时要能回退到当前任务态而不是 404。
    agent_tasks.issue_id 在仓内既有两种落法（`#n` 与裸 `n`），一并匹配。
    PR 订阅任务落带 scene 的 `#pr_<num>_<scene>`（见 event_pipeline 的订阅派发）：
    先按请求的完整伪 id 精确命中（`#pr_12_coding` 不被同 PR 其它 scene 的更新任务
    行顶替），精确键无任务行时才按 PR 号前缀回退到该 PR 的任一 scene；前缀用
    `#pr|_<num>|_%` + ESCAPE '|' 锚定，避免 `#pr_12_%` 的 `_` 通配误命中 `#pr_123_*`。
    返回值带出实际命中的 `issue_id`，调用方据此标注回退来源。
    没有任务行返回 None，调用方据此保留 404（不能把「无任何状态」伪造为 active）。
    """
    ref = str(issue_ref or "").strip()
    if not repo_key or not ref:
        return None
    base = ref.lstrip("#")
    cursor.execute(
        "SELECT issue_id, status, created_at, started_at, completed_at "
        "FROM agent_tasks WHERE repo_key=? AND issue_id IN (?,?) "
        "ORDER BY created_at DESC LIMIT 1",
        (str(repo_key), f"#{base}", base))
    row = cursor.fetchone()
    if not row:
        _m = _PR_REF_RE.match(base)
        if _m:
            cursor.execute(
                "SELECT issue_id, status, created_at, started_at, completed_at "
                "FROM agent_tasks WHERE repo_key=? AND issue_id LIKE ? ESCAPE '|' "
                "ORDER BY created_at DESC LIMIT 1",
                (str(repo_key), pr_task_like_pattern(int(_m.group(1)))))
            row = cursor.fetchone()
    if not row:
        return None
    return {
        "issue_id": row[0] or "",
        "status": row[1] or "",
        "created_at": row[2] or "",
        "started_at": row[3] or "",
        "completed_at": row[4] or "",
    }


def compose_status_fields(event_status, task, *,
                          event_created_at="", event_started_at="",
                          event_completed_at="") -> dict:
    """组装单条事件的 status 投影，供两个出口共用。

    ``task`` 为 `latest_task_status_map` 的任务行（None = 无任务行）。返回
    ``status/task_status/status_source/status_updated_at/status_conflict``：

    - events 行有 status 时一律采用它；任务行不同只置 ``status_conflict=True``；
    - events.status 为空才回退任务行（此时无冲突可言）；
    - 无任何状态时 ``status_source`` 为空串，不伪造来源。
    """
    task = task or {}
    task_status = task.get("status") if task else None
    conflict = bool(event_status and task_status and event_status != task_status)
    if event_status:
        status = event_status
        source = EVENT_STATUS_SOURCE
        updated = _event_status_updated_at(
            event_status, event_created_at, event_started_at, event_completed_at)
    elif task_status:
        status = task_status
        source = TASK_STATUS_SOURCE
        updated = _task_status_updated_at(
            task_status, task.get("created_at", ""),
            task.get("started_at", ""), task.get("completed_at", ""))
    else:
        status = ""
        source = ""
        updated = ""
    return {
        "status": status,
        "task_status": task_status,
        "status_source": source,
        "status_updated_at": normalize_event_time(updated),
        "status_conflict": conflict,
    }