from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone

from src.domains.runtime.agents.failure_info import (
    NO_SESSION_EVICT_REASON, NO_SESSION_REDISPATCH_CODE)
from src.domains.runtime.engine.queued_baseline import (
    agent_task_columns, queued_baseline_set_fragment)
from src.domains.runtime.engine.recovery_budget import (
    optional_reset_sql, recovery_increment_sql)
from src.domains.runtime.engine.transient_retry import (
    TASK_ERROR_SLOTS, _prune_task_errors, parse_task_errors)
from src.kernel.task_states import ACTIVE_TASK_STATUSES

log = logging.getLogger(__name__)

NO_SESSION_FAILURE_COUNTED_CODE = "NO_SESSION_FAILURE_COUNTED"
# 每任务最多无会话重派次数（与 scheduler 既有上限同源；scheduler 复用本常量）。
NO_SESSION_REDISPATCH_MAX = 1

CLAIMED_TASK_STATUSES = tuple(
    s for s in ACTIVE_TASK_STATUSES if s in ("dispatched", "running"))
CLAIMED_TASK_STATUS_SQL = ", ".join(f"'{s}'" for s in CLAIMED_TASK_STATUSES)


class NoSessionFailureRecordError(RuntimeError):
    pass


@dataclass(frozen=True)
class RedispatchContext:
    reason: str = ""
    statuses: tuple = CLAIMED_TASK_STATUSES
    expected_started_at: str | None = None
    original_reason: str = ""
    target_pool_tag: str = ""
    target_pool_agent_type: str = ""


def record_runtime_no_session_failure(c, rid, detail: str = "") -> dict:
    if not rid or int(rid) <= 0:
        return {}
    try:
        from src.domains.runtime.engine.backend_health import (
            note_no_session_blacklist)
        return note_no_session_blacklist(c, int(rid), detail=detail) or {}
    except Exception as _be:
        log.warning(f"no-session blacklist runtime {rid} failed: {_be}")
        raise NoSessionFailureRecordError(
            f"runtime {rid} no-session failure record failed: "
            f"{type(_be).__name__}") from _be


def _redispatch_entries(raw_errors) -> list:
    if isinstance(raw_errors, (list, tuple)):
        return list(raw_errors)
    return parse_task_errors(raw_errors)


def _failure_counted(entries, started_at, attempt) -> bool:
    _started = str(started_at or "")
    try:
        _attempt = int(attempt or 0)
    except (TypeError, ValueError):
        _attempt = 0
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        if entry.get("error_code") != NO_SESSION_FAILURE_COUNTED_CODE:
            continue
        try:
            _entry_attempt = int(entry.get("attempt") or 0)
        except (TypeError, ValueError) as _ee:
            log.debug(f"no-session recorded marker attempt invalid: {_ee}")
            continue
        if (str(entry.get("started_at") or "") == _started
                and _entry_attempt == _attempt):
            return True
    return False


def _recorded_entry(started_at, attempt, now: str) -> dict:
    try:
        _attempt = int(attempt or 0)
    except (TypeError, ValueError):
        _attempt = 0
    return {
        "error_code": NO_SESSION_FAILURE_COUNTED_CODE,
        "phase": "recover",
        "started_at": str(started_at or ""),
        "attempt": _attempt,
        "at": now,
    }


def _runtime_fail_count(c, rid) -> int:
    try:
        row = c.execute(
            "SELECT circuit_fail_count FROM agent_runtimes WHERE id=?",
            (int(rid),)).fetchone()
    except Exception as _be:
        log.warning(f"no-session fail count runtime {rid} read failed: {_be}")
        raise NoSessionFailureRecordError(
            f"runtime {rid} no-session fail count read failed: "
            f"{type(_be).__name__}") from _be
    try:
        return int(row[0] or 0) if row else 0
    except (TypeError, ValueError):
        return 0


def _store_errors(c, tid: str, entries: list) -> None:
    c.execute(
        "UPDATE agent_tasks SET errors=? WHERE id=?",
        (json.dumps(_prune_task_errors(entries), ensure_ascii=False), str(tid)))


def _record_no_session_failure(c, tid: str, rid, entries, *,
                               started_at, attempt, now: str,
                               detail: str = "") -> tuple[bool, int]:
    """记录一次无会话失败并返回 (recorded, fail_count)（幂等：同次尝试不重复计数）。"""
    if not (rid and int(rid) > 0):
        return False, 0
    if _failure_counted(entries, started_at, attempt):
        return False, _runtime_fail_count(c, rid)
    outcome = record_runtime_no_session_failure(c, int(rid), detail=detail)
    try:
        fail_count = int(outcome.get("fail_count") or 0)
    except (TypeError, ValueError):
        fail_count = 0
    entries.append(_recorded_entry(started_at, attempt, now))
    _store_errors(c, tid, entries)
    return True, fail_count


def _has_already_redispatched(c, tid: str, entries) -> bool:
    """任务是否已重派过：errors 标记或 DB 计数达到 NO_SESSION_REDISPATCH_MAX。"""
    if any(isinstance(e, dict) and e.get("error_code") == NO_SESSION_REDISPATCH_CODE
           for e in entries):
        return True
    try:
        _row = c.execute(
            "SELECT no_session_redispatch_count FROM agent_tasks WHERE id=?",
            (str(tid),)).fetchone()
        return bool(_row and int(_row[0] or 0) >= NO_SESSION_REDISPATCH_MAX)
    except (TypeError, ValueError) as _ve:
        log.debug(f"no-session redispatch count invalid: {_ve}")
        return False
    except Exception as _ce:
        log.debug(f"no-session redispatch count read failed: {_ce}")
        return False


def _redispatch_decision(evict: bool, already_redispatched: bool) -> bool:
    """是否执行无会话重派：达到驱逐阈值且未超过每任务重派上限。"""
    return bool(evict and not already_redispatched)


def _maybe_redispatch(c, tid: str, rid, ev_seq, entries, *,
                      evict: bool, started_at, redispatch_ctx):
    if not evict:
        return False
    expected_started = str(started_at) if started_at is not None else ""
    ctx = redispatch_ctx or RedispatchContext(
        reason=NO_SESSION_EVICT_REASON,
        expected_started_at=expected_started)
    return redispatch_no_session_task(c, tid, rid, ev_seq, entries, ctx=ctx)


def handle_no_session_eviction(c, tid: str, rid, ev_seq, raw_errors, *,
                               started_at=None, attempt=None,
                               detail: str = "",
                               redispatch_ctx: RedispatchContext | None = None) -> dict:
    from src.domains.runtime.engine.backend_health import should_evict_no_session
    now = datetime.now(timezone.utc).isoformat()
    entries = _redispatch_entries(raw_errors)
    recorded, fail_count = _record_no_session_failure(
        c, tid, rid, entries, started_at=started_at, attempt=attempt,
        now=now, detail=detail)
    evict = should_evict_no_session(fail_count)
    # Issue #6556 REQ-D08/REQ-B1：无会话驱逐重派复用 scheduler 既有「每任务最多
    # 重派 1 次」上限（NO_SESSION_REDISPATCH_MAX=1）。已重派过的任务再次命中
    # 驱逐阈值时不再换引擎重派，按无会话失败终态收敛（否则换 runtime 后计数
    # 归零可无上限跨引擎重派）。
    evict = _redispatch_decision(
        evict, _has_already_redispatched(c, tid, entries))
    redispatched = _maybe_redispatch(
        c, tid, rid, ev_seq, entries, evict=evict,
        started_at=started_at, redispatch_ctx=redispatch_ctx)
    return {
        "recorded": recorded,
        "fail_count": fail_count,
        "evict": evict,
        "redispatched": redispatched,
        "errors": entries,
    }


def _redispatch_entry(tid: str, reason: str, now: str, *,
                      original_reason: str = "",
                      target_pool_tag: str = "",
                      target_pool_agent_type: str = "") -> dict:
    entry = {
        "error_code": NO_SESSION_REDISPATCH_CODE,
        "redispatch_attempt": 1,
        "reason": str(reason or "")[:200],
        "task_id": str(tid),
        "at": now,
    }
    if original_reason:
        entry["original_reason"] = str(original_reason)[:200]
    if target_pool_tag:
        entry["target_pool_tag"] = target_pool_tag
    if target_pool_agent_type:
        entry["target_pool_agent_type"] = target_pool_agent_type
    return entry


def _redispatch_update_parts(cols, target_pool_tag: str,
                             target_pool_agent_type: str) -> tuple[list, list]:
    rc_assign = (
        "no_session_redispatch_count=COALESCE(no_session_redispatch_count,0)+1"
        if (not cols or "no_session_redispatch_count" in cols)
        else "attempts=COALESCE(attempts,0)+1")
    parts = [
        "status='queued'", "runtime_id=0", "started_at=NULL",
        "exit_code=NULL", "result_text=''", "completed_at=NULL",
        rc_assign + recovery_increment_sql(cols) + optional_reset_sql(cols),
    ]
    params: list = []
    if ((target_pool_tag or target_pool_agent_type)
            and (not cols or "pool_tag" in cols)):
        parts.extend(["pool_tag=?", "pool_agent_type=?"])
        params.extend([target_pool_tag, target_pool_agent_type])
    return parts, params


def redispatch_no_session_task(c, tid: str, rid, ev_seq, raw_errors,
                               *, ctx: RedispatchContext | None = None) -> bool:
    _ctx = ctx or RedispatchContext()
    _now = datetime.now(timezone.utc).isoformat()
    _errs = _redispatch_entries(raw_errors)
    _errs.append(_redispatch_entry(
        tid, _ctx.reason, _now, original_reason=_ctx.original_reason,
        target_pool_tag=_ctx.target_pool_tag,
        target_pool_agent_type=_ctx.target_pool_agent_type))
    _cols = agent_task_columns()
    _set_parts, _params = _redispatch_update_parts(
        _cols, _ctx.target_pool_tag, _ctx.target_pool_agent_type)
    _set_parts.extend(["errors=?", "created_at=?"])
    _params.extend([
        json.dumps(_prune_task_errors(_errs)[-TASK_ERROR_SLOTS:],
                   ensure_ascii=False),
        _now,
    ])
    _qbs_sql, _qbs_param = queued_baseline_set_fragment()
    _statuses = tuple(_ctx.statuses or CLAIMED_TASK_STATUSES)
    _status_ph = ", ".join("?" for _ in _statuses)
    _where = f"id=? AND status IN ({_status_ph})"
    _where_params = [str(tid), *_statuses]
    if _ctx.expected_started_at is not None:
        _where += " AND COALESCE(started_at,'')=?"
        _where_params.append(str(_ctx.expected_started_at))
    cur = c.execute(
        "UPDATE agent_tasks SET " + ", ".join(_set_parts) + _qbs_sql
        + f" WHERE {_where}",
        (*_params, *_qbs_param, *_where_params))
    if not (getattr(cur, "rowcount", 0) or 0):
        return False
    if rid and int(rid) > 0:
        try:
            from src.domains.runtime.engine.service import release_busy_slot
            release_busy_slot(int(rid), cursor=c)
        except Exception as _re:
            log.warning(f"no-session redispatch: release busy slot {rid} "
                        f"failed: {_re}")
    if ev_seq:
        try:
            c.execute("UPDATE events SET status='pending' "
                      "WHERE seq=? AND status IN ('running','pending')", (ev_seq,))
        except Exception as _ee:
            log.warning(f"no-session redispatch: reset event {ev_seq} to "
                        f"pending failed: {_ee}")
    log.info(f"no-session redispatch: task {tid} runtime {rid} -> queued "
             f"({_ctx.reason or '-'})")
    return True
