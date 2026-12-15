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
    if isinstance(task_or_errors, dict):
        errs = task_or_errors.get("errors")
    else:
        errs = task_or_errors
    return any(_entry_has_marker(e) for e in _parse_errors(errs))


def task_has_resume_marker_by_id(task_id: str) -> bool:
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