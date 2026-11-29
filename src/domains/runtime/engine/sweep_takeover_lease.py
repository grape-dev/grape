"""Takeover 租约过期回收 sweeper（Issue #4361）。

背景：takeover token 只有 12h TTL，过期只在读路径懒清理会话；本地 agent 断网/挂掉
后事件停在 ``takeover``（「接管中」），节点一直悬挂无人重派；而重派后旧 LocalRun 的
迟到 finish 还可能覆盖新 run。

本模块按 ``cleanup.py`` / ``sweep_no_session.py`` 的范式做周期回收：
  1. 扫描 ``takeover_sessions``：``status='active'`` 且 ``lease_expires_at>0`` 已过期；
  2. 条件 UPDATE 抢占：``status='expired' AND active_key=NULL AND generation=generation+1``
     —— ``AND status='active'`` 保证多副本单飞；代际 +1 让该会话的迟到写入立即
     ``409 stale_run``（围栏在状态判定之前，见 ``takeover.assert_run_generation``）；
  3. 吊销 tko_ token；
  4. 事件回落 ``queued``（审计语义上的「待重派」）；
  5. 写一条 ``admin_action`` 审计（action=``takeover_lease_expired``，含租约/心跳/代际/原因）；
  6. 复用 ``routes/events.py::redispatch_event_internal`` 重新派发当前节点（该通道自带
     ``redispatch`` / ``redispatch_failed`` 审计）；重派失败把事件收敛 ``failed`` 并写原因，
     不留 ``queued`` 悬挂。

调度：``takeover_lease_sweep_loop`` 独立 60s 循环（租约 15min + 60s grace → 断网约
16min 内回收，满足「20min 自动回落」验收），``_ReplicaLock`` 跨副本单飞；由
``src/api/server_tasks.py::start_event_tasks`` 启动（单进程 main 与四进程 Event 同函数）。
"""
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
    """结果计数（labels: claimed / empty / scan_failed）；计数器不可用时静默。"""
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
    """扫描并抢占过期 active 会话；返回本轮成功抢占的会话快照。"""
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
            # Issue #4361 复审 Standards#1：提交必须走 cleanup._commit() 惯用法，
            # 禁用游标直连 commit（connection 属性）——legacy 单库 MySQL 下
            # MySQLCompatCursor 无该属性，AttributeError 被吞 = 条件 UPDATE
            # 从未显式提交（#4303 同类缺陷）。own 模式 autocommit 由 _commit 短路。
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
    """事件回落 queued（回收后等待重派），返回是否可以继续重派。

    **不得降级终态**：若事件已被并行路径写成 completed/failed/cancelled（例如旧 run 的
    finish 在回收崩溃前刚好落库），保持终态并放弃重派——回收只处理「还在跑的接管」。
    条件 UPDATE 与 ``update_event_status`` 共用 ``db_lock → event_lock`` 锁序。
    """
    if not seq:
        return False
    try:
        from src.kernel.lock_instrument import event_lock

        # events / takeover_sessions 均归 runtime：统一走 runtime owner 游标（QA 复审硬违规 #2）。
        # 锁序与 update_event_status 一致（db_lock → event_lock）；own 模式由 _sweep_cursor 的
        # 独立连接 + autocommit 承担，避免与管理进程库混用导致「读不到刚抢占的会话」。
        with _sweep_cursor() as c, event_lock(seq):
            cur = c.execute(
                "UPDATE events SET status='queued' "
                "WHERE seq=? AND status NOT IN ('completed','failed','cancelled')",
                (seq,),
            )
            if getattr(cur, "rowcount", 0) or 0:
                # 同 Standards#1：禁止游标直连 commit（legacy 单库 MySQLCompatCursor
                # 无 connection 属性），统一 _commit() 惯用法；db_lock 为 RLock，
                # _sweep_cursor 临界区内重入安全（#4303）。
                _commit()
                return True
            c.execute("SELECT status FROM events WHERE seq=?", (seq,))
            row = c.fetchone()
        _status = str(row[0] or "") if row else ""
        if _status in _NON_TERMINAL:
            return True  # 已是可重派状态（上一轮部分成功），继续重派
        log.info(f"takeover-lease sweeper: event {seq} is {_status or 'missing'}, "
                 f"skip redispatch (terminal preserved)")
        return False
    except Exception as e:  # noqa: BLE001 - 回落失败不阻断后续审计；不重派免覆盖
        log.warning(f"takeover-lease sweeper: reset event {seq} to queued failed: {e}")
        return False


def _audit_reclaim(info: dict) -> None:
    """回收审计：admin_action，action=takeover_lease_expired（原因/租约/代际可查）。"""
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
    """抢占后复核：只有会话仍是 expired 才继续副作用（防与旧 run finish 竞态）。"""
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
    """复用内部重派通道把当前节点重新派发；失败把事件收敛 failed（不留 queued 悬挂）。"""
    seq = int(info.get("event_seq") or 0)
    if not seq:
        log.warning(f"takeover-lease sweeper: session {info.get('id')} has no event_seq, skip redispatch")
        return False
    try:
        from src.domains.runtime.routes.events import redispatch_event_internal

        redispatch_event_internal(seq, _SYSTEM_USER)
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
    """单轮检查 request-finish 等待窗口；超过窗口写 overdue 提醒，不吊销、不重派。

    为什么不能交给 15min 租约 sweeper：request-finish 之后 agent 已停止工作，
    但用户还没点 finish；如果按租约过期回收并重派，会重复执行同一节点、并丢掉
    已提交的完成内容。这里只标记 overdue + 写一条 task_message，保留会话给用户确认。
    """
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
    """单轮回收：返回成功回收（session expired）的会话数。幂等，可重复调用。"""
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
    """Event/单进程共用：周期回收过期 takeover 租约（默认 60s）。

    先睡一轮再扫：启动瞬间不急着判活（刚启动时租约数据可能正在被迁移/回填），
    也避免测试用 TestClient 触发 lifespan 时与用例造出的「人为过期」行抢处理。
    """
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
