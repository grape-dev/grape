from __future__ import annotations

import re
from src.kernel.task_states import SLOT_OCCUPYING_TASK_STATUSES
from src.kernel.time_utils import normalize_event_time
from src.domains.runtime.event_terminal import TERMINAL_EVENT_STATUSES

EVENT_STATUS_SOURCE = "events.status"
TASK_STATUS_SOURCE = "agent_tasks.status"

_TERMINAL_EVENT_STATUSES = frozenset({*TERMINAL_EVENT_STATUSES, "superseded"})
_TERMINAL_TASK_STATUSES = frozenset({"completed", "failed", "timeout_failed", "cancelled"})
_SLOT_OCCUPYING_STATUSES = frozenset(SLOT_OCCUPYING_TASK_STATUSES)

_SEQ_QUERY_BATCH = 500


def latest_task_status_map(cursor, seqs) -> dict:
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


_PR_REF_RE = re.compile(r"^pr_(\d+)(?:_.*)?$")


def pr_task_like_pattern(pr_num: int) -> str:
    return f"#pr|_{pr_num}|_%"


def latest_issue_task_status(cursor, repo_key, issue_ref):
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
