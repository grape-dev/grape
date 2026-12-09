"""Issue #4933：report_missing 级联取消后的「可恢复」语义与重派自愈。

背景（run 566 / Issue #321 实测）：
- 原任务被系统补偿级联置 ``cancelled``（原始回报丢失），同时终态收口撤销了任务级
  ``tk_`` 会话 token；
- 平台重派的 retry 进程沿用同一个 task / 环境快照，于是拿到已失效 token
  （``Invalid or expired``），a2a handoff 与 tasks complete 自报全部失败；
- 同 worker 关联链的评论/自报又被跨单一致性断言拦截，链条只能等用户手工 resume。

本模块把「级联取消 → 重派」做成可恢复语义，单一真源：
1. :func:`mark_resume_from_cascade`：系统补偿取消任务时写 ``resume-from-cascade``
   审计标记（幂等），表示该取消来自补偿而非用户主动收敛；触发面由关联事件的
   ``cascade_reason=report_missing_*`` 判定，用户终止（含反向回收）不写标记；
2. :func:`task_has_resume_marker`：识别任务是否携带该标记；
3. :func:`revive_and_reissue`：把 ``cancelled`` 且带标记的任务原子纠正为可执行态
   （默认 ``queued``），并**强制轮换签发新的 session token**（旧 token 立即作废）；
4. :func:`issue_cancelled_recoverable`：判断「Issue 已 cancelled，但上游真实交付已落盘」
   —— a2a handoff 与 tasks complete 据此放行下游/自报，不再一律拒绝。

设计取舍：
- 标记本身不改变任务状态，也不自动重派（不复活用户主动取消的单）；
- 只有显式重派 / 自报路径调用 :func:`revive_and_reissue` 才真正纠正状态并换发 token；
- 所有 DB 读写走 owner 域（runtime）路由，失败一律降级为「不可恢复」，不误放行。
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

from src.kernel.config import log

#: 任务 ``errors`` 中的审计码（可被 :func:`task_has_resume_marker` 识别）
CASCADE_RESUME_AVAILABLE = "CASCADE_RESUME_AVAILABLE"
CASCADE_RESUMED = "CASCADE_RESUMED"

#: 对外/审计可见的标记名（a2a detail、errors.note、result 文案共用）
RESUME_FROM_CASCADE = "resume-from-cascade"

#: ``agent_tasks.errors`` 只保留最近 N 条（与 transient_retry.TASK_ERROR_SLOTS 对齐）
_ERROR_SLOTS = 5

_MARKER_CODES = (CASCADE_RESUME_AVAILABLE, CASCADE_RESUMED)


# B2 数值五源（MR !2672 平台复审）：50 为有界扫描 policy bound，防 db_lock 内长扫，
# 与 event_store._QA_VERDICT_SCAN_LIMIT 同款口径；env 可覆盖以便测量后调参。
# UPSTREAM_DELIVERED_SCAN_LIMIT=<undecided: 需要单 Issue 历史事件量分布测量>
import os as _scan_env_mod
_UPSTREAM_DELIVERED_SCAN_LIMIT = int(
    (_scan_env_mod.environ.get("GRAPE_UPSTREAM_DELIVERED_SCAN_LIMIT") or "50").strip() or 50)

def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_errors(raw) -> list:
    if isinstance(raw, list):
        return [e for e in raw]
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return []
    return data if isinstance(data, list) else []


def _entry_has_marker(entry) -> bool:
    if not isinstance(entry, dict):
        return False
    if str(entry.get("error_code") or "") in _MARKER_CODES:
        return True
    if entry.get("resume_from_cascade") or entry.get("resume-from-cascade"):
        return True
    return str(entry.get("note") or "").find(RESUME_FROM_CASCADE) >= 0


def task_has_resume_marker(task_or_errors) -> bool:
    """任务（dict）或 ``errors`` 原始值是否携带 ``resume-from-cascade`` 标记。"""
    if isinstance(task_or_errors, dict):
        errs = task_or_errors.get("errors")
    else:
        errs = task_or_errors
    return any(_entry_has_marker(e) for e in _parse_errors(errs))


def task_has_resume_marker_by_id(task_id: str) -> bool:
    """按 task_id 读库判断任务是否携带 ``resume-from-cascade`` 标记（读失败=False）。"""
    if not task_id:
        return False
    try:
        from src.kernel.db_registry import cursor_for

        with cursor_for("runtime") as c:
            row = c.execute(
                "SELECT errors FROM agent_tasks WHERE id=?", (task_id,)
            ).fetchone()
    except Exception as e:  # noqa: BLE001 - 标记探测失败按「无标记」处理
        log.warning(f"cascade_resume: probe marker failed for {task_id}: {e}")
        return False
    return bool(row) and task_has_resume_marker(row[0])


def event_report_missing_cascade(event_seq) -> bool:
    """事件是否由 ``report_missing`` 补偿级联收敛（而非用户主动终止）。

    Issue #4933 复审：用户手动终止事件会先写事件终态（result=用户手动终止，
    ``cascade_reason`` 为空），随后任务取消只走终态保护、不再覆盖归因；因此
    ``cascade_reason in (synthesized, backfilled)`` 才是「原始回报丢失 → 系统补偿」
    的可靠判据。查询失败/无事件一律 False（fail-closed，不误标）。
    """
    if not event_seq:
        return False
    from src.domains.runtime.engine import cascade as _cascade

    reason = ""
    try:
        from src.kernel.db_registry import cursor_for

        with cursor_for("runtime") as c:
            row = c.execute(
                "SELECT cascade_reason FROM events WHERE seq=?", (event_seq,)
            ).fetchone()
            if row:
                reason = str(row[0] or "").strip()
    except Exception as e:  # noqa: BLE001 - 老库缺列/查询失败 → 不可恢复
        log.warning(f"cascade_resume: probe event cascade reason failed "
                    f"seq={event_seq}: {e}")
        return False
    return reason in _cascade.CASCADE_REASONS


def task_report_missing_cascade(task_id: str) -> bool:
    """任务关联事件是否由 report_missing 补偿级联收敛（无 event_seq → False）。"""
    if not task_id:
        return False
    try:
        from src.kernel.db_registry import cursor_for

        with cursor_for("runtime") as c:
            row = c.execute(
                "SELECT event_seq FROM agent_tasks WHERE id=?", (task_id,)
            ).fetchone()
    except Exception as e:  # noqa: BLE001
        log.warning(f"cascade_resume: probe task event failed for {task_id}: {e}")
        return False
    return bool(row and row[0]) and event_report_missing_cascade(row[0])


def mark_resume_from_cascade(task_id: str, *, reason: str = "", trigger: str = "",
                             only_cancelled: bool = True) -> bool:
    """给系统补偿取消的任务写 ``resume-from-cascade`` 标记（幂等）。

    默认只在任务仍为 ``cancelled`` 时写（不误标用户主动取消以外的态）；重派重建出的
    新任务已是 ``queued``，调用方传 ``only_cancelled=False`` 补写溯源标记。
    已带标记直接返回 True（不追加重复行）。写失败返回 False，不抛异常。
    """
    if not task_id:
        return False
    try:
        from src.kernel.db_registry import cursor_for

        with cursor_for("runtime", write=True) as c:
            row = c.execute(
                "SELECT status, errors FROM agent_tasks WHERE id=?", (task_id,)
            ).fetchone()
            if not row:
                return False
            _status = str(row[0] or "")
            if only_cancelled and _status != "cancelled":
                return False
            errs = _parse_errors(row[1])
            if task_has_resume_marker(errs):
                return True
            errs.append({
                "error_code": CASCADE_RESUME_AVAILABLE,
                "resume_from_cascade": True,
                "reason": (reason or "report_missing cascade cancel")[:200],
                "trigger": (trigger or "")[:64],
                "at": _now_iso(),
            })
            c.execute(
                "UPDATE agent_tasks SET errors=? WHERE id=?"
                + (" AND status='cancelled'" if only_cancelled else ""),
                (json.dumps(errs[-_ERROR_SLOTS:], ensure_ascii=False), task_id),
            )
        log.info(f"cascade_resume: task {task_id} marked {RESUME_FROM_CASCADE} "
                 f"(trigger={trigger or '-'})")
        return True
    except Exception as e:  # noqa: BLE001 - 审计标记失败不得中断补偿
        log.warning(f"cascade_resume: mark resume marker failed for {task_id}: {e}")
        return False


def revive_and_reissue(task_id: str, *, reason: str = "", trigger: str = "cascade_resume",
                       target_status: str = "queued") -> dict:
    """把带 ``resume-from-cascade`` 标记的 cancelled 任务纠正为可执行态并换发 token。

    返回 ``{ok, task_id, status, token_reissued, reason}``：
    - 非 cancelled / 无标记 → ``ok=False``（不复活用户主动取消的单）；
    - 状态纠正与 token 轮换是两步（token 归 mgmt 库，状态归 runtime 库），
      先纠正状态再 ``sync_task_session_token(force=True)``；
    - token 轮换失败不回滚状态，但 ``token_reissued=False`` 明确回传（调用方不得
      假装成功继续用旧 token）。
    """
    if not task_id:
        return {"ok": False, "task_id": "", "status": "", "token_reissued": False,
                "reason": "missing task_id"}
    _prev_status = ""
    try:
        from src.kernel.db_registry import cursor_for

        with cursor_for("runtime", write=True) as c:
            row = c.execute(
                "SELECT status, errors, event_seq FROM agent_tasks WHERE id=?",
                (task_id,),
            ).fetchone()
            if not row:
                return {"ok": False, "task_id": task_id, "status": "", "token_reissued": False,
                        "reason": "task_missing"}
            _prev_status = str(row[0] or "")
            errs = _parse_errors(row[1])
            if _prev_status != "cancelled" or not task_has_resume_marker(errs):
                return {"ok": False, "task_id": task_id, "status": _prev_status,
                        "token_reissued": False, "reason": "not_resumable"}
            _evt_seq = row[2] or 0
            errs.append({
                "error_code": CASCADE_RESUMED,
                "resume_from_cascade": True,
                "from_status": _prev_status,
                "reason": (reason or "")[:200],
                "trigger": (trigger or "")[:64],
                "at": _now_iso(),
            })
            c.execute(
                "UPDATE agent_tasks SET status=?, started_at=NULL, completed_at=NULL, "
                "exit_code=NULL, stream_ended=0, self_reported=0, errors=? "
                "WHERE id=? AND status='cancelled'",
                (target_status, json.dumps(errs[-_ERROR_SLOTS:], ensure_ascii=False), task_id),
            )
            _changed = getattr(c, "rowcount", 0) or 0
            if not _changed:
                return {"ok": False, "task_id": task_id, "status": "cancelled",
                        "token_reissued": False, "reason": "race_lost"}
            # 事件若仍停在级联 cancelled，同步回 pending，供重派/自报继续。
            if _evt_seq:
                try:
                    c.execute(
                        "UPDATE events SET status='pending', completed_at='' "
                        "WHERE seq=? AND status='cancelled'", (_evt_seq,))
                except Exception as _ee:  # noqa: BLE001 - 事件回写失败不阻断任务复活
                    log.warning(f"cascade_resume: reset event {_evt_seq} failed: {_ee}")
    except Exception as e:  # noqa: BLE001
        log.warning(f"cascade_resume: revive task {task_id} failed: {e}")
        return {"ok": False, "task_id": task_id, "status": _prev_status,
                "token_reissued": False, "reason": f"revive_failed:{type(e).__name__}"}

    _token = ""
    try:
        from src.domains.runtime.engine.service import sync_task_session_token

        _token = sync_task_session_token(task_id, force=True) or ""
    except Exception as e:  # noqa: BLE001
        log.warning(f"cascade_resume: reissue token failed for {task_id}: {e}")
    if _token:
        log.info(f"cascade_resume: task {task_id} resumed {_prev_status}->{target_status}, "
                 f"session token reissued (trigger={trigger})")
    else:
        log.warning(f"cascade_resume: task {task_id} resumed but token reissue returned empty "
                    f"(trigger={trigger})")
    return {"ok": True, "task_id": task_id, "status": target_status,
            "token_reissued": bool(_token), "reason": ""}


def upstream_delivered(repo_key: str, issue_number) -> bool:
    """该 Issue 是否已有真实上游结论落盘（补偿回填 / 结构化完成事件）。

    用于「Issue 已 cancelled，但流水线其实已交付上游节点」的自动恢复判定。
    查询失败 / 无命中一律返回 False（fail-closed，不误放行用户真实取消的单）。
    """
    if not repo_key or issue_number in (None, ""):
        return False
    _num = str(issue_number).strip().lstrip("#")
    if not _num:
        return False
    _ids = (_num, f"#{_num}")
    try:
        from src.kernel.db_registry import cursor_for

        with cursor_for("runtime") as c:
            try:
                rows = c.execute(
                    "SELECT status, cascade_reason, structured_output, result "
                    "FROM events WHERE repo_key=? AND issue_id IN (?,?) "
                    "ORDER BY seq DESC LIMIT %d" % _UPSTREAM_DELIVERED_SCAN_LIMIT,
                    (repo_key, _ids[0], _ids[1]),
                ).fetchall()
            except Exception:
                # 老库缺 cascade 列：退回基础列判定（结构化完成事件仍可识别）
                rows = c.execute(
                    "SELECT status, '', structured_output, result "
                    "FROM events WHERE repo_key=? AND issue_id IN (?,?) "
                    "ORDER BY seq DESC LIMIT %d" % _UPSTREAM_DELIVERED_SCAN_LIMIT,
                    (repo_key, _ids[0], _ids[1]),
                ).fetchall()
    except Exception as e:  # noqa: BLE001
        log.warning(f"cascade_resume: upstream delivered probe failed "
                    f"repo={repo_key} issue=#{_num}: {e}")
        return False
    from src.domains.runtime.engine import cascade as _cascade

    for status, cascade_reason, structured, result in rows:
        _status = str(status or "")
        _reason = str(cascade_reason or "")
        if _reason == _cascade.REASON_BACKFILLED:
            return True
        if _status in ("completed", "failed") and str(structured or "").strip():
            return True
    return False


def node_work_completed(event_seq) -> bool:
    """源节点事件的工作是否已真实完成（Issue #5248 轻量交棒判据）。

    用于「节点工作已完成但任务/事件被系统级联取消」：此时允许下游 A2A 继续，
    而不是一律 ``task_cancelled``。判据（任一命中即完成）：
    - 事件 ``status == completed``；
    - 事件已有结构化产出 ``structured_output``；
    - 事件为 ``report_missing_backfilled``（原始回报丢失但真实结论已回填）。

    ``report_missing_synthesized`` 是补偿文案（无真实结论），**不算完成**。
    查询失败/事件缺失一律 False（fail-closed，不误放行用户真实取消的单）。
    """
    try:
        _seq = int(event_seq or 0)
    except (TypeError, ValueError):
        return False
    if _seq <= 0:
        return False
    try:
        from src.kernel.db_registry import cursor_for

        with cursor_for("runtime") as c:
            try:
                row = c.execute(
                    "SELECT status, cascade_reason, structured_output, result "
                    "FROM events WHERE seq=?", (_seq,)).fetchone()
            except Exception:
                row = c.execute(
                    "SELECT status, '', '', result FROM events WHERE seq=?",
                    (_seq,)).fetchone()
    except Exception as e:  # noqa: BLE001 - 判定失败按未完成处理
        log.warning(f"cascade_resume: node work probe failed seq={_seq}: {e}")
        return False
    if not row:
        return False
    _status = str(row[0] or "")
    _reason = str(row[1] or "")
    _structured = str(row[2] or "").strip()
    if _status == "completed":
        return True
    if _structured:
        return True
    from src.domains.runtime.engine import cascade as _cascade
    if _reason == _cascade.REASON_BACKFILLED:
        return True
    return False


def issue_cancelled_recoverable(repo_key: str, issue_number) -> bool:
    """Issue 处于 cancelled 且上游已交付 → 允许下游 a2a/自报继续（自动恢复）。

    与 :func:`upstream_delivered` 同源；issue 查询失败按不可恢复处理。
    """
    if not repo_key or issue_number in (None, ""):
        return False
    _num = str(issue_number).strip().lstrip("#")
    if not _num:
        return False
    try:
        from src.kernel.issue_ident import is_native_issue_ident, native_issue_number

        if not is_native_issue_ident(_num):
            return False
        _native = native_issue_number(_num)
        from src.kernel.db_registry import cursor_for

        with cursor_for("runtime") as c:
            row = c.execute(
                "SELECT status FROM issue WHERE repo_key=? AND issue_number=? "
                "AND status='cancelled' LIMIT 1",
                (repo_key, _native),
            ).fetchone()
    except Exception as e:  # noqa: BLE001
        log.warning(f"cascade_resume: issue recoverable probe failed "
                    f"repo={repo_key} issue=#{_num}: {e}")
        return False
    if not row:
        return False
    return upstream_delivered(repo_key, _native)