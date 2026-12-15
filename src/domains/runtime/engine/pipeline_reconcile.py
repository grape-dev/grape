# -*- coding: utf-8 -*-
from __future__ import annotations

import os
import threading
import time
from datetime import datetime, timezone

from src.kernel.config import log
from src.kernel.issue_ident import is_actionable_issue_number, native_issue_number
from src.domains.runtime.engine.finish_reason import counts_as_success

_DEFAULT_LOOKBACK_HOURS = 6
try:
    _RETRY_SECONDS = max(0, int(os.environ.get("PIPELINE_ADVANCE_RETRY_SECONDS", "600")))
except (TypeError, ValueError):
    _RETRY_SECONDS = 600
_last_attempt: dict[str, float] = {}
# 同进程单飞：Mgmt 入口存在两条 patrol_loop（server_tasks + lifespan 兜底），
# 会同时进本函数；单飞让第二路直接跳过，避免重复扫描/抢同一任务。
_run_lock = threading.Lock()

_ADVANCEABLE_ISSUE_STATUS = ("active", "processing", "awaiting_input")


def _lookback_seconds() -> float:
    raw = os.environ.get("PIPELINE_ADVANCE_LOOKBACK_HOURS", "")
    try:
        hours = float(raw) if raw else _DEFAULT_LOOKBACK_HOURS
    except (TypeError, ValueError):
        hours = _DEFAULT_LOOKBACK_HOURS
    return max(0.25, hours) * 3600


def _is_missing_column_error(exc) -> bool:
    msg = str(exc).lower()
    if "no such column" in msg or "unknown column" in msg:
        return True
    if "column" in msg and ("does not exist" in msg or "not found" in msg):
        return True
    code = getattr(exc, "args", [None])[0] if getattr(exc, "args", None) else None
    return code == 1054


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


def _candidate_tasks(limit: int) -> list[dict]:
    from src.kernel.bulk_read import reader

    with reader("runtime") as c:
        _base_sql = (
            "SELECT id, repo_key, issue_id, agent_type, event_seq, completed_at"
            "{_exit}"
            " FROM agent_tasks "
            "WHERE status='completed' AND event_seq>0 AND completed_at IS NOT NULL "
            "AND issue_id LIKE '#%' "
            "ORDER BY completed_at DESC LIMIT ?")
        try:
            c.execute(_base_sql.format(_exit=", exit_code"), (int(limit),))
        except Exception as _exc:
            # 仅「列不存在」才降级：其它故障（连接断开/语法错）必须上抛，避免静默
            # 关闭 exit_code 守卫（Issue #4902 复审）。
            if not _is_missing_column_error(_exc):
                raise
            c.execute(_base_sql.format(_exit=""), (int(limit),))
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
            # Issue #4328：单条任务异常（脏 ident / 脏时间戳 / 未知数据形态）
            # 只隔离本任务，绝不中断整轮——候选窗口内后续单号仍会被推进。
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
    # Issue #4902：completed 但非零退出 → 不是成功收口，禁止自动推进下游。
    # 成功判据复用终态单一来源，避免与 health_scorer/finish_reason 规则分叉。
    if not counts_as_success(status="completed", exit_code=task.get("exit_code")):
        stats["skipped"] += 1
        return
    # Issue #4328：native_issue_number() 已产出平台原生 str|int，直接透传即可；
    # 业务层再 int() 会打死 gitee 字符串 ident（#3055 口径）。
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
    # 下游已在途（异步交办尚未推进 stage 的窗口）→ 让在途路径负责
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
        # 执行期异常与「谓词不满足」区分：计入 errored，便于告警定位。
        stats["errored"] += 1
        log.warning(f"pipeline-advance: task {task_id} hook failed: {_e}")
        return
    action = str((result or {}).get("action") or "")
    _seq = int((result or {}).get("seq") or 0)
    # append_event 撞幂等键会返回负 seq（已有事件）：不是本次推进，不能计入
    # advanced；否则统计会虚高，且掩盖「历史自动事件失败/已存在」的真实状态。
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
        # C3：自动推进是写操作，必须与手动入口同口径留审计行。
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
# 首次升级后按窗口重复提示：长跑进程里单条脏数据会持续命中，逐轮 ERROR 会在
# 5 分钟一轮的节奏下刷屏（PR #2149 复审 Optional）。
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