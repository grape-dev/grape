from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta, timezone

from src.domains.runtime.engine.cleanup import _sweep_cursor

log = logging.getLogger(__name__)

NO_SESSION_FAIL_SECONDS = int(os.environ.get("CLAIM_NO_SESSION_FAIL_SECONDS", "90"))
RECENT_MESSAGE_ACTIVE_SECONDS = int(os.environ.get("RUNTIME_RECENT_MESSAGE_ACTIVE_SECONDS", "180"))
MAX_NO_SESSION_RETRIES = int(os.environ.get("CLAIM_NO_SESSION_MAX_RETRIES", "3"))

FAIL_TXT = ("claimed but the engine session never started "
            "(runtime_session_id empty; the worker never spawned the engine process)")


def sweep_claim_without_session_once() -> int:
    now = datetime.now(timezone.utc)
    cutoff = (now - timedelta(seconds=NO_SESSION_FAIL_SECONDS)).isoformat()
    msg_cutoff = (now - timedelta(seconds=RECENT_MESSAGE_ACTIVE_SECONDS)).isoformat()
    fixed = 0
    retried = 0
    try:
        with _sweep_cursor() as c:
            c.execute(
                "SELECT t.id, t.runtime_id, t.event_seq, COALESCE(t.attempts,0), "
                "COALESCE(t.started_at,'') FROM agent_tasks t "
                "WHERE t.status IN ('running','dispatched') "
                "AND COALESCE(t.runtime_session_id,'')='' "
                "AND COALESCE(t.started_at, t.created_at) < ? "
                "AND NOT EXISTS (SELECT 1 FROM task_messages m "
                "                WHERE m.task_id=t.id AND m.created_at > ?)",
                (cutoff, msg_cutoff))
            rows = c.fetchall()
            for tid, rid, ev_seq, attempts, started_snap in rows:
                from src.domains.runtime.engine.takeover import (
                    EXPECT_NO_GENERATION, terminate_for_requeue_safe)
                _exp_gen = started_snap or EXPECT_NO_GENERATION
                terminate_for_requeue_safe(str(tid), reason="no_session_requeue",
                                           actor="sweeper/no_session",
                                           expected_started_at=_exp_gen)
                if int(attempts or 0) < MAX_NO_SESSION_RETRIES:
                    _att = int(attempts or 0) + 1
                    from src.domains.runtime.engine.service import _queued_baseline_set_fragment
                    _qbs_sql, _qbs_param = _queued_baseline_set_fragment()
                    cur = c.execute(
                        "UPDATE agent_tasks SET status='queued', attempts=?, started_at=NULL"
                        + _qbs_sql + " WHERE id=? AND status IN ('running','dispatched') "
                        "AND COALESCE(started_at,'')=?",
                        (_att,) + _qbs_param + (tid, started_snap))
                    if not (getattr(cur, "rowcount", 0) or 0):
                        continue
                    retried += 1
                    log.info(f"sweeper: task {tid} claimed without an engine session for "
                             f">{NO_SESSION_FAIL_SECONDS}s -> requeued "
                             f"(attempt {_att}/{MAX_NO_SESSION_RETRIES})")
                    if ev_seq:
                        try:
                            c.execute("UPDATE events SET status='pending' "
                                      "WHERE seq=? AND status IN ('running','pending')", (ev_seq,))
                        except Exception as _ee:
                            log.debug(f"sweeper: reset event {ev_seq} to pending failed: {_ee}")
                    if rid and int(rid) > 0:
                        try:
                            from src.domains.runtime.engine.service import release_busy_slot
                            release_busy_slot(int(rid), cursor=c)
                        except Exception as _re:
                            log.debug(f"sweeper: release busy slot {rid} failed: {_re}")
                    continue
                cur = c.execute(
                    "UPDATE agent_tasks SET status='failed', exit_code=1, "
                    "result_text=?, completed_at=? "
                    "WHERE id=? AND status IN ('running','dispatched') "
                    "AND COALESCE(started_at,'')=?",
                    (FAIL_TXT, now.isoformat(), tid, started_snap))
                if not (getattr(cur, "rowcount", 0) or 0):
                    continue
                fixed += 1
                log.info(f"sweeper: task {tid} claimed without an engine session for "
                         f">{NO_SESSION_FAIL_SECONDS}s -> failed")
                if ev_seq:
                    try:
                        from src.domains.runtime.engine.service import _cascade_event_terminal
                        _cascade_event_terminal(c, ev_seq, "failed", exit_code=1,
                                                failure_phase="recover")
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
    if retried:
        log.info(f"sweeper: requeued {retried} claim-without-session task(s) for retry")
    return fixed
