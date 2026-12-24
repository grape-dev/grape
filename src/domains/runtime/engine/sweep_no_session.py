from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timedelta, timezone

from src.domains.runtime.engine.cleanup import _sweep_cursor
from src.domains.runtime.agents.failure_info import (
    ENGINE_START_FAILURE_ERROR_TYPE, claim_no_session_fail_seconds,
    engine_start_failure_text)
from src.domains.runtime.engine.transient_retry import (
    _prune_task_errors, parse_task_errors)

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
                "COALESCE(t.errors,'') FROM agent_tasks t "
                "WHERE t.status IN ('running','dispatched') "
                "AND TRIM(COALESCE(t.runtime_session_id,''))='' "
                "AND COALESCE(t.started_at, t.created_at) < ? "
                "AND NOT EXISTS (SELECT 1 FROM task_messages m "
                "                WHERE m.task_id=t.id)",
                (cutoff,))
            rows = c.fetchall()
            for tid, rid, ev_seq, _attempts, started_snap, waited_base, raw_errors in rows:
                from src.domains.runtime.engine.takeover import (
                    EXPECT_NO_GENERATION, terminate_for_requeue_safe)
                terminate_for_requeue_safe(
                    str(tid), reason="no_session_engine_start_failure",
                    actor="sweeper/no_session",
                    expected_started_at=(started_snap or EXPECT_NO_GENERATION),
                    reissue_token=False)
                _waited = _waited_seconds(waited_base)
                _fail_txt = engine_start_failure_text(_waited, no_session_fail_seconds)
                _errs = parse_task_errors(raw_errors)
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
                    "WHERE id=? AND status IN ('running','dispatched') "
                    "AND COALESCE(started_at,'')=?",
                    (_fail_txt, json.dumps(_prune_task_errors(_errs), ensure_ascii=False),
                     now.isoformat(), tid, started_snap))
                if not (getattr(cur, "rowcount", 0) or 0):
                    continue
                fixed += 1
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
                        log.debug(f"sweeper: release busy slot {rid} failed: {_re}")
            try:
                c.connection.commit()
            except Exception as _ce:
                log.debug(f"sweeper: commit after no-session reclaim failed: {_ce}")
    except Exception as e:
        log.warning(f"sweeper claim-without-session sweep failed: {e}")
        return fixed
    return fixed
