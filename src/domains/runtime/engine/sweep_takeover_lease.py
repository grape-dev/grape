from __future__ import annotations

import asyncio
import json
import os
import time

from src.kernel.config import log
from src.domains.runtime.engine.cleanup import _ReplicaLock, _commit, _sweep_cursor

# 租约过期后的宽限：避免边界处「心跳已在途」被误判失联（15min 租约 + 60s ≪ 20min 验收）。
LEASE_GRACE_SECONDS = int(os.environ.get("GRAPE_TAKEOVER_LEASE_GRACE", "60"))
# 独立扫描间隔（默认 60s，与 15min cleanup sweeper 解耦，保证回收时延）。
LEASE_SWEEP_INTERVAL = int(os.environ.get("GRAPE_TAKEOVER_LEASE_SWEEP_INTERVAL", "60"))
# 单轮处理上限：积压时避免一次性扫全表占住 Event 进程。
LEASE_SWEEP_BATCH = int(os.environ.get("GRAPE_TAKEOVER_LEASE_SWEEP_BATCH", "50"))
# request-finish 等待用户确认的提醒窗口；与 takeover.TAKEOVER_FINISH_WAIT 同源环境变量。
FINISH_WAIT_SECONDS = int(os.environ.get("GRAPE_TAKEOVER_FINISH_WAIT", "1800"))


# A13 观测接入（Issue #4361 架构守护）：sweeper 回收结果计数。注册失败降级 None，
# 不阻断扫描路径；模式对齐 stale_uid.py（同层唯一注册点，tests 直接 import 本模块）。
_takeover_lease_sweep_total = None
try:  # pragma: no cover - 主控环境必有 prometheus_client，降级分支难在单测覆盖
    from prometheus_client import Counter as _PC
    from src.domains.insight import public as _obs_public
    _takeover_lease_sweep_total = _PC(
        "grape_runtime_takeover_lease_sweep_total",
        "takeover lease sweeper outcomes (claimed / empty / failed)",
        ["outcome"], registry=_obs_public.prometheus_registry())
except Exception as _e:  # noqa: BLE001
    _takeover_lease_sweep_total = None
    log.warning(f"takeover lease sweep counter unavailable: {type(_e).__name__}: {_e}")


def _metrics_inc(outcome: str) -> None:
    try:
        if _takeover_lease_sweep_total is not None:
            _takeover_lease_sweep_total.labels(outcome=outcome).inc()
    except Exception:  # noqa: BLE001 - 观测失败不影响回收主路径
        pass

_REASON = "takeover lease expired (no heartbeat within lease window)"

# 系统身份：内部通道用它绕过「用户级」归属校验（api_key 作用域已限定；审计 actor 可读）。
# 不能传真实用户 —— sweeper 没有请求上下文，也不应以某人为归因。
_SYSTEM_USER = {"id": 0, "username": "system:sweeper", "auth_type": "api_key",
                "token": "-", "token_type": "api_key"}


def _now() -> int:
    return int(time.time())


def _now_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat()


def _claim_expired(now: int) -> list[dict]:
    cutoff = int(now) - max(0, LEASE_GRACE_SECONDS)
    claimed: list[dict] = []
    try:
        with _sweep_cursor() as c:
            c.execute(
                "SELECT id, task_id, event_seq, repo_key, issue_id, agent_type, generation, "
                "       lease_expires_at, last_heartbeat_at "
                "FROM takeover_sessions "
                "WHERE status='active' AND lease_expires_at>0 AND lease_expires_at<? "
                "AND (finish_requested_at IS NULL OR finish_requested_at=0) "
                "ORDER BY lease_expires_at ASC LIMIT ?",
                (cutoff, max(1, LEASE_SWEEP_BATCH)),
            )
            rows = c.fetchall()
            for row in rows:
                (sid, task_id, event_seq, repo_key, issue_id, agent_type,
                 generation, lease_exp, heartbeat) = row
                # 条件 UPDATE：只有仍 active 的行会被抢占（并发安全 / 幂等）。
                # generation+1：被回收会话的旧代写入立即 stale_run。
                # 条件 UPDATE（CAS）：status 仍 active 且 lease 仍是扫描时读到的那一值才抢占。
                # 期间有心跳续租（lease 变了）→ rowcount=0，本轮跳过（防误杀正常续租）。
                cur = c.execute(
                    "UPDATE takeover_sessions SET status='expired', active_key=NULL, "
                    "generation=COALESCE(generation,0)+1, updated_at=? "
                    "WHERE id=? AND status='active' AND lease_expires_at=?",
                    (_now_iso(), sid, int(lease_exp or 0)),
                )
                if not (getattr(cur, "rowcount", 0) or 0):
                    continue
                claimed.append({
                    "id": str(sid or ""),
                    "task_id": str(task_id or ""),
                    "event_seq": int(event_seq or 0),
                    "repo_key": str(repo_key or ""),
                    "issue_id": str(issue_id or ""),
                    "agent_type": str(agent_type or ""),
                    "generation": int(generation or 0) + 1,
                    "lease_expires_at": int(lease_exp or 0),
                    "last_heartbeat_at": int(heartbeat or 0),
                })
            _commit()
    except Exception as e:  # noqa: BLE001 - 扫描失败下轮重试
        log.warning(f"takeover-lease sweeper: scan failed: {e}")
        _metrics_inc("scan_failed")
        return []
    _metrics_inc("claimed" if claimed else "empty")
    return claimed


def _revoke(token_task_id: str) -> None:
    if not token_task_id:
        return
    try:
        from src.kernel.auth_sdk.auth_token import revoke_takeover_token

        revoke_takeover_token(token_task_id)
    except Exception as e:  # noqa: BLE001 - 吊销失败不阻断回收
        log.warning(f"takeover-lease sweeper: revoke token task={token_task_id} failed: {e}")


_NON_TERMINAL = ("queued", "running", "pending", "dispatched", "takeover")


def _prepare_event_queued(seq: int) -> bool:
    if not seq:
        return False
    try:
        from src.kernel.lock_instrument import event_lock

        with _sweep_cursor() as c, event_lock(seq):
            cur = c.execute(
                "UPDATE events SET status='queued' "
                "WHERE seq=? AND status NOT IN ('completed','failed','cancelled')",
                (seq,),
            )
            if getattr(cur, "rowcount", 0) or 0:
                _commit()
                return True
            c.execute("SELECT status FROM events WHERE seq=?", (seq,))
            row = c.fetchone()
        _status = str(row[0] or "") if row else ""
        if _status in _NON_TERMINAL:
            return True
        log.info(f"takeover-lease sweeper: event {seq} is {_status or 'missing'}, "
                 f"skip redispatch (terminal preserved)")
        return False
    except Exception as e:  # noqa: BLE001 - 回落失败不阻断后续审计；不重派免覆盖
        log.warning(f"takeover-lease sweeper: reset event {seq} to queued failed: {e}")
        return False


def _audit_reclaim(info: dict) -> None:
    try:
        from src.domains.runtime.event_store import append_event

        _issue_id = str(info.get("issue_id") or "")
        append_event(
            repo_key=str(info.get("repo_key") or ""),
            event_type="admin_action",
            title=f"Admin takeover_lease_expired: event #{info.get('event_seq')}",
            issue_id=_issue_id if _issue_id.startswith("#") else "",
            agent_type="",
            source="system",
            actor=_SYSTEM_USER["username"],
            summary=(f"接管会话 {info.get('id')} 租约过期（lease_expires_at="
                     f"{info.get('lease_expires_at')}, last_heartbeat_at="
                     f"{info.get('last_heartbeat_at')}, generation={info.get('generation')}）"
                     f"，回收并重派节点 {info.get('agent_type') or '-'}"),
            payload={
                "action": "takeover_lease_expired",
                "actor": _SYSTEM_USER["username"],
                "time": _now_iso(),
                "target_event_seq": info.get("event_seq"),
                "target_task_id": info.get("task_id"),
                "takeover_id": info.get("id"),
                "generation": info.get("generation"),
                "lease_expires_at": info.get("lease_expires_at"),
                "last_heartbeat_at": info.get("last_heartbeat_at"),
                "reason": _REASON,
            },
            status="completed",
        )
    except Exception as e:  # noqa: BLE001 - 审计失败不阻断回收
        log.warning(f"takeover-lease sweeper: audit reclaim failed session={info.get('id')}: {e}")


def _session_still_expired(session_id: str) -> bool:
    if not session_id:
        return False
    try:
        with _sweep_cursor() as c:
            c.execute("SELECT status FROM takeover_sessions WHERE id=?", (session_id,))
            row = c.fetchone()
        return bool(row) and str(row[0] or "") == "expired"
    except Exception as e:  # noqa: BLE001
        log.warning(f"takeover-lease sweeper: recheck session {session_id} failed: {e}")
        return False


def _redispatch_takeover_node(info: dict) -> bool:
    seq = int(info.get("event_seq") or 0)
    if not seq:
        log.warning(f"takeover-lease sweeper: session {info.get('id')} has no event_seq, skip redispatch")
        return False
    try:
        from src.domains.runtime.routes.events import redispatch_event_internal

        # Issue #6820：重派默认按场景当前绑定自愈；这里显式固定意图，不依赖缺省值。
        redispatch_event_internal(seq, _SYSTEM_USER, refresh_binding=True)
        log.info(f"takeover-lease sweeper: redispatched event {seq} "
                 f"(session={info.get('id')} agent={info.get('agent_type') or '-'})")
        return True
    except Exception as e:  # noqa: BLE001 - HTTPException 也在此收敛
        _err = str(getattr(e, "detail", e))[:400]
        log.warning(f"takeover-lease sweeper: redispatch event {seq} failed: {_err}")
        try:
            from src.domains.runtime.event_store import update_event_status

            update_event_status(
                seq, "failed",
                result=f"{_REASON}; redispatch failed: {_err}",
            )
        except Exception as _ue:  # noqa: BLE001
            log.warning(f"takeover-lease sweeper: mark event {seq} failed failed: {_ue}")
        return False


def sweep_finish_wait_once(now: int | None = None) -> int:
    _now_i = int(now if now is not None else _now())
    cutoff = _now_i - max(0, FINISH_WAIT_SECONDS)
    touched: list[tuple[str, str]] = []
    try:
        with _sweep_cursor() as c:
            c.execute(
                "SELECT id, task_id, finish_requested_at, warnings_json "
                "FROM takeover_sessions "
                "WHERE status='active' AND finish_requested_at>0 AND finish_requested_at<=? "
                "ORDER BY finish_requested_at ASC LIMIT ?",
                (cutoff, max(1, LEASE_SWEEP_BATCH)),
            )
            rows = c.fetchall()
            for sid, task_id, finish_at, warnings_json in rows:
                try:
                    warnings = json.loads(str(warnings_json or "[]"))
                except Exception:
                    warnings = []
                if not isinstance(warnings, list):
                    warnings = []
                if "finish_wait_overdue" in warnings:
                    continue
                warnings.append("finish_wait_overdue")
                cur = c.execute(
                    "UPDATE takeover_sessions SET warnings_json=?, updated_at=? "
                    "WHERE id=? AND status='active' AND finish_requested_at=?",
                    (json.dumps(warnings, ensure_ascii=False), _now_iso(), sid, int(finish_at or 0)),
                )
                if getattr(cur, "rowcount", 0):
                    touched.append((str(sid or ""), str(task_id or "")))
            _commit()
    except Exception as e:  # noqa: BLE001 - 提醒失败下轮重试，不影响 token/会话
        log.warning(f"takeover finish-wait sweeper: scan failed: {e}")
        _metrics_inc("finish_wait_scan_failed")
        return 0
    for sid, task_id in touched:
        try:
            from src.domains.runtime.engine.takeover import append_takeover_messages
            append_takeover_messages(
                task_id=task_id,
                entries=[{"type": "warning",
                          "content": f"request-finish 已等待超过 {FINISH_WAIT_SECONDS // 60} 分钟，"
                                     f"等待用户确认；确认前禁止继续写进展（session={sid}）。"}],
                actor="system:takeover",
            )
        except Exception as e:  # noqa: BLE001
            log.warning(f"takeover finish-wait sweeper: notify task={task_id} failed: {e}")
    if touched:
        log.info(f"takeover finish-wait sweeper: marked {len(touched)} overdue session(s)")
    # QA round-9 F2（A13）：finish-wait 子路径与租约回收子路径（claimed/empty/scan_failed）
    # 同口径计数——每个 sweeper 结果都必须可观测，缺一个 label 就是盲区。
    _metrics_inc("finish_wait_overdue" if touched else "finish_wait_clear")
    return len(touched)


def sweep_expired_takeover_leases_once(now: int | None = None) -> int:
    _now_i = int(now if now is not None else _now())
    claimed = _claim_expired(_now_i)
    reclaimed = 0
    for info in claimed:
        reclaimed += 1
        # 抢占后复核：旧 run 可能在抢占后立刻 finish（finish 入口围栏已过），
        # 此时会话已不是 expired → 放弃副作用，避免把终态事件降级重派。
        if not _session_still_expired(info.get("id") or ""):
            log.info(f"takeover-lease sweeper: session {info.get('id')} changed after claim, "
                     f"skip side effects")
            continue
        _revoke(info.get("task_id") or "")
        _audit_reclaim(info)
        if not _prepare_event_queued(int(info.get("event_seq") or 0)):
            continue
        _redispatch_takeover_node(info)
    if reclaimed:
        log.info(f"takeover-lease sweeper: reclaimed {reclaimed} expired session(s)")
    return reclaimed


async def takeover_lease_sweep_loop() -> None:
    await asyncio.sleep(LEASE_SWEEP_INTERVAL)
    while True:
        _lock = _ReplicaLock("grape:sweeper:takeover_lease")
        if not await asyncio.to_thread(_lock.acquire):
            log.debug("takeover-lease sweeper: 另一副本正在清扫，本轮跳过")
            await asyncio.sleep(LEASE_SWEEP_INTERVAL)
            continue
        try:
            _n = await asyncio.to_thread(sweep_expired_takeover_leases_once)
            _overdue = await asyncio.to_thread(sweep_finish_wait_once)
            if _n or _overdue:
                log.info(f"takeover-lease sweeper round: reclaimed={_n} "
                         f"finish_wait_overdue={_overdue}")
        except Exception as e:  # noqa: BLE001
            log.warning(f"takeover-lease sweeper loop error: {e}")
        finally:
            await asyncio.to_thread(_lock.release)
        await asyncio.sleep(LEASE_SWEEP_INTERVAL)
