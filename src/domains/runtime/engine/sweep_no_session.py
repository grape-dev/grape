from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone

from src.domains.runtime.engine.cleanup import _sweep_cursor
from src.domains.runtime.agents.failure_info import (
    ENGINE_START_FAILURE_ERROR_TYPE, claim_no_session_fail_seconds,
    engine_session_never_started, engine_start_failure_text,
    session_start_failure_status)
from src.domains.runtime.engine.no_session_redispatch import (
    CLAIMED_TASK_STATUS_SQL, NoSessionFailureRecordError,
    handle_no_session_eviction)
from src.domains.runtime.engine.transient_retry import (
    _prune_task_errors)

log = logging.getLogger(__name__)


def _waited_seconds(started_snap) -> float | None:
    if not started_snap:
        return None
    try:
        from src.domains.runtime.engine.health import parse_dt
        ts = parse_dt(started_snap)
        if ts is None:
            return None
        return max(datetime.now(timezone.utc).timestamp() - ts, 0.0)
    except Exception:
        return None


def _rollback_warn(c, context: str) -> None:
    try:
        c.connection.rollback()
    except Exception as _rbe:
        log.warning(f"{context} rollback failed: {_rbe}")


def _commit_warn(c, context: str) -> bool:
    try:
        c.connection.commit()
        return True
    except Exception as _ce:
        log.warning(f"{context} commit failed: {_ce}")
        _rollback_warn(c, context)
        return False


def _fail_claim_without_session(c, tid: str, rid, ev_seq, waited_base,
                                entries: list, no_session_fail_seconds: int,
                                now: datetime, started_snap) -> bool:
    _waited = _waited_seconds(waited_base)
    _fail_txt = engine_start_failure_text(_waited, no_session_fail_seconds)
    _errs = list(entries)
    _errs.append({
        "error_code": "NO_SESSION",
        "message": _fail_txt,
        "phase": "recover",
        "stalled": False,
        "retryable": False,
    })
    cur = c.execute(
        "UPDATE agent_tasks SET status='failed', exit_code=1, "
        "result_text=?, errors=?, completed_at=? "
        f"WHERE id=? AND status IN ({CLAIMED_TASK_STATUS_SQL}) "
        "AND COALESCE(started_at,'')=?",
        (_fail_txt, json.dumps(_prune_task_errors(_errs), ensure_ascii=False),
         now.isoformat(), tid, started_snap))
    if not (getattr(cur, "rowcount", 0) or 0):
        return False
    log.info(f"sweeper: task {tid} claimed without an engine session for "
             f">{no_session_fail_seconds}s -> failed (engine start failure)")
    if ev_seq:
        try:
            from src.domains.runtime.engine.service import _cascade_event_terminal
            _cascade_event_terminal(
                c, ev_seq, "failed", exit_code=1,
                failure_phase="recover",
                failure_error_type=ENGINE_START_FAILURE_ERROR_TYPE,
                failure_message=_fail_txt)
        except Exception as _ce:
            log.debug(f"sweeper: cascade event {ev_seq} failed: {_ce}")
    if rid and int(rid) > 0:
        try:
            from src.domains.runtime.engine.service import release_busy_slot
            release_busy_slot(int(rid), cursor=c)
        except Exception as _re:
            log.warning(f"sweeper: release busy slot {rid} failed: {_re}")
    return True


def sweep_claim_without_session_once() -> int:
    no_session_fail_seconds = claim_no_session_fail_seconds()
    now = datetime.now(timezone.utc)
    cutoff = (now - timedelta(seconds=no_session_fail_seconds)).isoformat()
    fixed = 0
    try:
        with _sweep_cursor() as c:
            c.execute(
                "SELECT t.id, t.runtime_id, t.event_seq, COALESCE(t.attempts,0), "
                "COALESCE(t.started_at,''), COALESCE(t.started_at, t.created_at), "
                "COALESCE(t.errors,''), COALESCE(t.runtime_session_id,'') "
                "FROM agent_tasks t "
                f"WHERE t.status IN ({CLAIMED_TASK_STATUS_SQL}) "
                "AND TRIM(COALESCE(t.runtime_session_id,''))='' "
                "AND COALESCE(t.started_at, t.created_at) < ? "
                "AND NOT EXISTS (SELECT 1 FROM task_messages m "
                "                WHERE m.task_id=t.id)",
                (cutoff,))
            rows = c.fetchall()
            for (tid, rid, ev_seq, _attempts, started_snap, waited_base,
                 raw_errors, rsid) in rows:
                _session_status = session_start_failure_status(
                    raw_errors, started_at=started_snap)
                _never_started = engine_session_never_started(
                    rsid, None, raw_errors, started_snap)
                if not _session_status and not _never_started:
                    continue
                if _never_started:
                    from src.domains.runtime.engine.takeover import (
                        EXPECT_NO_GENERATION, terminate_for_requeue_safe)
                    terminate_for_requeue_safe(
                        str(tid), reason="no_session_engine_start_failure",
                        actor="sweeper/no_session",
                        expected_started_at=(started_snap or EXPECT_NO_GENERATION),
                        reissue_token=False)
                _detail = (
                    f"task {tid} worker reported {_session_status}"
                    if _session_status else
                    f"task {tid} no engine session for "
                    f">{no_session_fail_seconds}s")
                try:
                    _outcome = handle_no_session_eviction(
                        c, str(tid), rid, ev_seq, raw_errors,
                        started_at=started_snap, attempt=_attempts,
                        detail=_detail)
                except NoSessionFailureRecordError as _nfe:
                    log.warning(
                        f"sweeper: record no-session failure task {tid} "
                        f"failed: {_nfe}")
                    _rollback_warn(c, "sweeper no-session record")
                    return 0
                if _outcome.get("evict"):
                    if _outcome.get("redispatched"):
                        if not _commit_warn(c, "sweeper no-session redispatch"):
                            return 0
                    continue
                if _session_status:
                    continue
                if _fail_claim_without_session(
                        c, str(tid), rid, ev_seq, waited_base,
                        _outcome.get("errors") or [], no_session_fail_seconds,
                        now, started_snap):
                    fixed += 1
            if not _commit_warn(c, "sweeper: no-session reclaim"):
                return 0
    except Exception as e:
        log.warning(f"sweeper claim-without-session sweep failed: {e}")
        return fixed
    return fixed
