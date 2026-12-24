"""Measure the windows behind the repository analysis status.

Read-only. Run inside the deployment so the numbers come from the same schema
the status endpoint reads:

    python scripts/measure_analysis_windows.py

Reports three numbers:
- dispatch-to-first-message latency: how long a triggered analysis may stay
  without a claimed execution;
- inter-message gaps: the heartbeat cadence a dead run breaks;
- step durations: the quiet span a long single step produces (no message in
  between), which the heartbeat window must not mistake for a dead run.
"""
import json
import statistics
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

BATCH = 5000


def _stamp(value) -> datetime:
    """DB timestamps mix naive local values and aware UTC strings."""
    parsed = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.now().astimezone().tzinfo)
    return parsed


def _pct(values, p):
    if not values:
        return None
    ordered = sorted(values)
    k = max(0, min(len(ordered) - 1, int(round(p * (len(ordered) - 1)))))
    return round(ordered[k], 1)


def main() -> int:
    from src.kernel import db_registry

    skipped = 0
    pages = 0
    by_task: dict[str, list[tuple]] = defaultdict(list)
    with db_registry.cursor("runtime") as c:
        c.execute("SELECT task_id, agent_task_id, created_at FROM autopilot_executions "
                  "WHERE agent_task_id IS NOT NULL AND agent_task_id <> ''")
        execs = c.fetchall()
        last_seq = -1
        while True:
            c.execute("SELECT seq, task_id, type, created_at FROM task_messages "
                      "WHERE seq > ? ORDER BY seq LIMIT ?", (last_seq, BATCH))
            batch = c.fetchall()
            if not batch:
                break
            pages += 1
            for seq, task_id, typ, created_at in batch:
                last_seq = int(seq)
                try:
                    by_task[str(task_id)].append((int(seq), typ, _stamp(created_at)))
                except (TypeError, ValueError):
                    skipped += 1

    dispatch, gaps, steps = [], [], []
    for _task_id, agent_task_id, created_at in execs:
        msgs = sorted(by_task.get(str(agent_task_id)) or [], key=lambda x: x[0])
        if not msgs:
            continue
        try:
            dispatch.append((msgs[0][2] - _stamp(created_at)).total_seconds())
        except (TypeError, ValueError):
            skipped += 1

    open_step: dict[str, datetime] = {}
    for task_id, msgs in by_task.items():
        msgs.sort(key=lambda x: x[0])
        for _seq, typ, ts in msgs:
            if typ in ("step_start", "step"):
                open_step[task_id] = ts
            elif typ in ("step_finish", "step_end") and task_id in open_step:
                try:
                    steps.append((ts - open_step.pop(task_id)).total_seconds())
                except TypeError:
                    skipped += 1
        for a, b in zip(msgs, msgs[1:]):
            try:
                gap = (b[2] - a[2]).total_seconds()
            except TypeError:
                skipped += 1
                continue
            if gap >= 0:
                gaps.append(gap)

    report = {
        "pages": pages,
        "rows_skipped": skipped,
        "executions_with_claim": len(execs),
        "tasks_with_messages": len(by_task),
        "dispatch_to_first_message_s": {
            "n": len(dispatch), "p50": _pct(dispatch, 0.50),
            "p95": _pct(dispatch, 0.95),
            "max": round(max(dispatch), 1) if dispatch else None,
        },
        "message_gap_s": {
            "n": len(gaps), "p50": _pct(gaps, 0.50), "p95": _pct(gaps, 0.95),
            "p99": _pct(gaps, 0.99),
            "max": round(max(gaps), 1) if gaps else None,
            "mean": round(statistics.mean(gaps), 1) if gaps else None,
        },
        "step_duration_s": {
            "n": len(steps), "p50": _pct(steps, 0.50), "p95": _pct(steps, 0.95),
            "p99": _pct(steps, 0.99),
            "max": round(max(steps), 1) if steps else None,
        },
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
