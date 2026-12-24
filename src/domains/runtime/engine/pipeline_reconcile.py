from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime, timezone

from src.kernel.config import log
from src.kernel.issue_ident import is_actionable_issue_number, native_issue_number
from src.domains.runtime.engine.finish_reason import counts_as_success
from src.domains.runtime.schema_probe import available_columns

_DEFAULT_LOOKBACK_HOURS = 6
try:
    _RETRY_SECONDS = max(0, int(os.environ.get("PIPELINE_ADVANCE_RETRY_SECONDS", "600")))
except (TypeError, ValueError):
    _RETRY_SECONDS = 600
_last_attempt: dict[str, float] = {}
_run_lock = threading.Lock()

_ADVANCEABLE_ISSUE_STATUS = ("active", "processing", "awaiting_input")


def _lookback_seconds() -> float:
    raw = os.environ.get("PIPELINE_ADVANCE_LOOKBACK_HOURS", "")
    try:
        hours = float(raw) if raw else _DEFAULT_LOOKBACK_HOURS
    except (TypeError, ValueError):
        hours = _DEFAULT_LOOKBACK_HOURS
    return max(0.25, hours) * 3600


def _age_seconds(ts) -> float | None:
    text = str(ts or "").strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    try:
        return (datetime.now(timezone.utc) - dt).total_seconds()
    except Exception as _e:
        log.debug(f"pipeline-advance: completed_at parse failed ({ts}): {_e}")
        return None


_OPTIONAL_TASK_COLUMNS = ("exit_code", "failure_category", "errors", "result_text")


def _candidate_tasks(limit: int) -> list[dict]:
    from src.kernel.bulk_read import reader

    with reader("runtime") as c:
        extra = "".join(f", {col}" for col in available_columns(
            c, "agent_tasks", _OPTIONAL_TASK_COLUMNS))
        c.execute(
            "SELECT id, repo_key, issue_id, agent_type, event_seq, completed_at"
            f"{extra} FROM agent_tasks "
            "WHERE status='completed' AND event_seq>0 AND completed_at IS NOT NULL "
            "AND issue_id LIKE '#%' "
            "ORDER BY completed_at DESC LIMIT ?",
            (int(limit),))
        cols = [d[0] for d in c.description]
        rows = [dict(zip(cols, r)) for r in c.fetchall()]
    return rows


def _issue_state(repo_key: str, issue_number: str | int) -> dict:
    from src.kernel.bulk_read import reader

    with reader("runtime") as c:
        c.execute(
            "SELECT status, stage FROM issue WHERE repo_key=? AND issue_number=? "
            "ORDER BY id LIMIT 1",
            (repo_key, issue_number),
        )
        row = c.fetchone()
    if not row:
        return {}
    return {"status": (row[0] or ""), "stage": (row[1] or "")}


def _should_attempt(task_id: str, now: float) -> bool:
    prev = _last_attempt.get(task_id) or 0
    if now - prev < _RETRY_SECONDS:
        return False
    if len(_last_attempt) > 5000:
        _last_attempt.clear()
    _last_attempt[task_id] = now
    return True


def reconcile_pipeline_progress(limit: int = 200,
                                lookback_hours: float | None = None) -> dict:
    from src.kernel import org_metrics
    from src.kernel.otel import feature_span

    with feature_span("pipeline.advance", {"limit": int(limit),
                                           "lookback_hours": lookback_hours}) as span:
        stats = _reconcile_guarded(limit, lookback_hours)
        if span is not None:
            try:
                for _key in ("advanced", "scanned", "skipped", "errored"):
                    span.set_attribute(_key, int(stats.get(_key) or 0))
                span.set_attribute("busy", bool(stats.get("busy")))
            except Exception as _se:
                log.debug(f"pipeline-advance: span attribute failed: {_se}")
        try:
            org_metrics.observe_pipeline_advance(stats)
        except Exception as _e:
            log.debug(f"pipeline-advance: metrics observe skipped: {_e}")
        return stats


def _reconcile_guarded(limit: int, lookback_hours: float | None) -> dict:
    if not _run_lock.acquire(blocking=False):
        return {"scanned": 0, "advanced": 0, "skipped": 0, "errored": 0,
                "actions": [], "busy": True}
    try:
        return _reconcile_locked(limit, lookback_hours)
    finally:
        _run_lock.release()


def _reconcile_locked(limit: int, lookback_hours: float | None) -> dict:
    now = time.time()
    cutoff = (lookback_hours if lookback_hours is not None
              else _lookback_seconds() / 3600.0) * 3600
    stats = {"scanned": 0, "advanced": 0, "skipped": 0, "errored": 0,
             "actions": []}
    for task in _candidate_tasks(limit):
        stats["scanned"] += 1
        try:
            _advance_task(task, now, cutoff, stats)
        except Exception as _e:
            stats["errored"] += 1
            log.warning(
                f"pipeline-advance: task {task.get('id')} errored, "
                f"continue rest: {type(_e).__name__}: {_e}")
    _escalate_all_error_rounds(stats)
    return stats


def _advance_task(task: dict, now: float, cutoff: float, stats: dict) -> None:
    from src.domains.runtime.engine.service import run_auto_advance_hook
    from src.domains.runtime.public import has_inflight

    task_id = str(task.get("id") or "")
    repo_key = str(task.get("repo_key") or "")
    agent_type = str(task.get("agent_type") or "").strip()
    issue_id = str(task.get("issue_id") or "")
    issue_number = native_issue_number(issue_id)
    if not task_id or not repo_key or not agent_type:
        stats["skipped"] += 1
        return
    if not is_actionable_issue_number(issue_number):
        stats["skipped"] += 1
        return
    age = _age_seconds(task.get("completed_at"))
    if age is None or age < 0 or age > cutoff:
        stats["skipped"] += 1
        return
    _errors = task.get("errors")
    if isinstance(_errors, str) and _errors.strip():
        try:
            _errors = json.loads(_errors)
        except (TypeError, ValueError):
            pass
    _failure_info = None
    _category = str(task.get("failure_category") or "").strip()
    if _category:
        _failure_info = {"finish_reason": _category}
    if not counts_as_success(
            status="completed", exit_code=task.get("exit_code"),
            errors=_errors, result=task.get("result_text") or "",
            failure_info=_failure_info):
        stats["skipped"] += 1
        return
    state = _issue_state(repo_key, issue_number)
    if not state:
        stats["skipped"] += 1
        return
    if str(state.get("status") or "") not in _ADVANCEABLE_ISSUE_STATUS:
        stats["skipped"] += 1
        return
    if str(state.get("stage") or "").strip() != agent_type:
        stats["skipped"] += 1
        return
    try:
        if has_inflight(repo_key, issue_id):
            stats["skipped"] += 1
            return
    except Exception as _e:
        log.warning(f"pipeline-advance: has_inflight check failed "
                    f"task={task_id}: {_e}")
        stats["skipped"] += 1
        return
    if not _should_attempt(task_id, now):
        stats["skipped"] += 1
        return
    try:
        result = run_auto_advance_hook(
            task_id, repo_key, issue_id, agent_type,
            int(task.get("event_seq") or 0), result_text="")
    except Exception as _e:
        stats["errored"] += 1
        log.warning(f"pipeline-advance: task {task_id} hook failed: {_e}")
        return
    action = str((result or {}).get("action") or "")
    _seq = int((result or {}).get("seq") or 0)
    if action in ("a2a", "recheck") and _seq > 0:
        stats["advanced"] += 1
        action_row = {
            "task_id": task_id, "repo_key": repo_key, "issue_id": issue_id,
            "agent": agent_type, "action": action,
            "next": (result or {}).get("next_role") or "",
            "seq": _seq,
        }
        stats["actions"].append(action_row)
        log.info(f"pipeline-advance: {agent_type}->{action_row['next']} "
                 f"task={task_id} issue={repo_key}/{issue_id} "
                 f"action={action} seq={_seq}")
        try:
            from src.domains.mgmt import public as mgmt_public
            mgmt_public.log_audit(
                "issue_pipeline_advanced",
                user_id="0", operator_id="0",
                detail={"source": "pipeline_advance",
                        "task_id": task_id, "repo_key": repo_key,
                        "issue_id": issue_id, "from": agent_type,
                        "to": action_row["next"], "action": action,
                        "seq": _seq},
            )
        except Exception as _ae:
            log.warning(f"pipeline-advance: audit write failed task={task_id}: {_ae}")
    else:
        stats["skipped"] += 1


_ALL_ERROR_ROUNDS_ALERT = 3
_ALL_ERROR_ROUNDS_REPEAT = 12
_all_error_rounds = 0


def _escalate_all_error_rounds(stats: dict) -> None:
    global _all_error_rounds
    if stats.get("errored") and not stats.get("advanced"):
        _all_error_rounds += 1
        first_escalation = _all_error_rounds == _ALL_ERROR_ROUNDS_ALERT
        repeat_window = (_all_error_rounds > _ALL_ERROR_ROUNDS_ALERT
                         and _all_error_rounds % _ALL_ERROR_ROUNDS_REPEAT == 0)
        if first_escalation or repeat_window:
            log.error(
                f"pipeline-advance: {_all_error_rounds} consecutive rounds with "
                f"errors and zero advance scanned={stats.get('scanned', 0)} "
                f"errored={stats.get('errored', 0)}")
    else:
        _all_error_rounds = 0
