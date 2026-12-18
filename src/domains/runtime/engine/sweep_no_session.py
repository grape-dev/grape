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

RECENT_MESSAGE_ACTIVE_SECONDS = int(os.environ.get("RUNTIME_RECENT_MESSAGE_ACTIVE_SECONDS", "180"))
# Issue #6507：认领后从未建会话是「引擎没起来」，不是任务失败——回队只会被同一引擎
# 再次认领再次卡住，直到 AttemptsExhausted。超阈值即一次性收敛为引擎启动失败终态，
# 与 recover-orphans 的无会话分支同阈值、同文案、同归因。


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
    msg_cutoff = (now - timedelta(seconds=RECENT_MESSAGE_ACTIVE_SECONDS)).isoformat()
    fixed = 0
    try:
        # 用 sweeper 专用游标（三库拓扑走独立连接），避免与请求路径抢进程级 db_lock
        with _sweep_cursor() as c:
            c.execute(
                "SELECT t.id, t.runtime_id, t.event_seq, COALESCE(t.attempts,0), "
                "COALESCE(t.started_at,''), COALESCE(t.started_at, t.created_at), "
                "COALESCE(t.errors,'') FROM agent_tasks t "
                "WHERE t.status IN ('running','dispatched') "
                "AND TRIM(COALESCE(t.runtime_session_id,''))='' "
                "AND COALESCE(t.started_at, t.created_at) < ? "
                "AND NOT EXISTS (SELECT 1 FROM task_messages m "
                "                WHERE m.task_id=t.id AND m.created_at > ?)",
                (cutoff, msg_cutoff))
            rows = c.fetchall()
            for tid, rid, ev_seq, _attempts, started_snap, waited_base, raw_errors in rows:
                # 慢启动 worker 在判死后仍可能拉起引擎跑已失败任务：吊销其 tko_/tk_
                # 并终止本机引擎。代次闸门（started_snap）保证快照后被重新 claim 的
                # 新执行不被误终止。
                from src.domains.runtime.engine.takeover import (
                    EXPECT_NO_GENERATION, terminate_for_requeue_safe)
                # 该路径随后把任务判死、不再起跑，无需换发新 token。
                terminate_for_requeue_safe(
                    str(tid), reason="no_session_engine_start_failure",
                    actor="sweeper/no_session",
                    expected_started_at=(started_snap or EXPECT_NO_GENERATION),
                    reissue_token=False)
                # Issue #6507：无会话超阈值即引擎启动失败终态，不再回队重派。
                # 等待时长以 COALESCE(started_at, created_at) 为准，与查询判超阈值同源，
                # 保证 started_at 为空的 ghost running 行也带 waited 证据。
                # 保留代次条件（started_at 快照）保证幂等：快照后被新 worker 重新
                # claim 的行 rowcount=0，不误伤新执行。
                _waited = _waited_seconds(waited_base)
                _fail_txt = engine_start_failure_text(_waited, no_session_fail_seconds)
                # Issue #6745：终态写结构化诊断，补偿路径可读取失败阶段与可重试性。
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
