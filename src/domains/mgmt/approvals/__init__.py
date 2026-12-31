"""Issue #6633: human-in-the-loop approval for agent-initiated Issue reopen.

The gate in ``git_repo_api.update_issue`` turns a session-token ``state=reopen``
into a pending approval instead of a bare 403. The approval state lives in the
mgmt-owned database so a decision made in another process sees the same record.
"""
from __future__ import annotations

import time
import uuid
from datetime import datetime, timezone

from src.kernel.config import log

STATUS_PENDING = "pending"
STATUS_APPROVED = "approved"
STATUS_DENIED = "denied"
STATUS_EXPIRED = "expired"

# rationale: Issue #6633 requirement 3 — 未批准或超时保持 closed；30 分钟覆盖人工处理窗口，
# 超时审批单置 expired 需重新发起，避免长期悬空审批被事后利用。
TTL_SECONDS = 30 * 60
# rationale: Issue #6633 requirement 3 — 限频（如 1 次/分钟）防重试风暴；固定值避免部署漂移。
RATE_LIMIT_SECONDS = 60
# rationale: Issue #6633 requirement 5 — 同一 Issue 短窗口内 reopen 超阈值拒绝并告警；
# 10 分钟窗口最多 3 次：保留人工误关修正余量，第 4 次即判定关-开循环并 429 告警。
WINDOW_SECONDS = 10 * 60
WINDOW_LIMIT = 3

_TABLE = "grape_t_issue_reopen_approvals"
_TABLE_READY_CONN = None


class ReopenApprovalError(Exception):
    def __init__(self, code: str, message: str, status: int = 409, **extra):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.extra = extra

    def detail(self) -> dict:
        out = {"code": self.status, "error_code": self.code, "message": self.message}
        out.update(self.extra)
        return out


def _db():
    from src.kernel.owner_db import db_pair

    return db_pair("mgmt")


def _ensure_table() -> None:
    global _TABLE_READY_CONN
    db, db_lock = _db()
    if _TABLE_READY_CONN is db:
        return
    with db_lock:
        db.execute(f"""
            CREATE TABLE IF NOT EXISTS {_TABLE} (
                request_id VARCHAR(64) PRIMARY KEY,
                repo_key VARCHAR(255) NOT NULL,
                issue_number VARCHAR(64) NOT NULL,
                requester_session_key VARCHAR(255) DEFAULT '',
                requester_user_id VARCHAR(64) DEFAULT '',
                owner_user_id VARCHAR(64) DEFAULT '',
                status VARCHAR(16) NOT NULL DEFAULT 'pending',
                reason VARCHAR(512) DEFAULT '',
                created_at BIGINT NOT NULL DEFAULT 0,
                expires_at BIGINT NOT NULL DEFAULT 0,
                decided_at BIGINT DEFAULT 0,
                decided_by VARCHAR(64) DEFAULT '',
                consumed_at BIGINT DEFAULT 0,
                execution_result VARCHAR(32) DEFAULT '',
                execution_detail VARCHAR(1024) DEFAULT '',
                updated_at BIGINT NOT NULL DEFAULT 0
            )
        """)
        db.commit()
        _TABLE_READY_CONN = db


def _now() -> int:
    return int(time.time())


def _row_to_dict(row) -> dict:
    keys = ("request_id", "repo_key", "issue_number", "requester_session_key",
            "requester_user_id", "owner_user_id", "status", "reason", "created_at",
            "expires_at", "decided_at", "decided_by", "consumed_at",
            "execution_result", "execution_detail", "updated_at")
    if isinstance(row, dict):
        return {k: row.get(k) for k in keys}
    return dict(zip(keys, row))


def _select(request_id: str):
    _ensure_table()
    db, db_lock = _db()
    with db_lock:
        return db.cursor().execute(
            f"SELECT request_id, repo_key, issue_number, requester_session_key, "
            f"requester_user_id, owner_user_id, status, reason, created_at, expires_at, "
            f"decided_at, decided_by, consumed_at, execution_result, execution_detail, "
            f"updated_at FROM {_TABLE} WHERE request_id=?",
            (request_id,)).fetchone()


def _mark_expired(request_id: str) -> None:
    db, db_lock = _db()
    with db_lock:
        db.execute(
            f"UPDATE {_TABLE} SET status=?, updated_at=? WHERE request_id=? AND status=?",
            (STATUS_EXPIRED, _now(), request_id, STATUS_PENDING))
        db.commit()


def get_request(request_id: str) -> dict | None:
    row = _select(request_id)
    if not row:
        return None
    rec = _row_to_dict(row)
    if rec["status"] == STATUS_PENDING and int(rec["expires_at"] or 0) <= _now():
        _mark_expired(request_id)
        rec["status"] = STATUS_EXPIRED
    return rec


def _audit(action: str, rec: dict, actor: str = "", **extra) -> None:
    try:
        from src.domains.mgmt import public as _mgmt_public

        detail = {
            "action": action,
            "request_id": rec.get("request_id") or "",
            "repo_key": rec.get("repo_key") or "",
            "issue_number": rec.get("issue_number") or 0,
            "requester_user_id": rec.get("requester_user_id") or "",
            "approver": rec.get("decided_by") or actor,
            "executor": "platform",
            "status": rec.get("status") or "",
            "ts": _now(),
        }
        detail.update(extra)
        _mgmt_public.log_audit(
            "issue_reopen_approval",
            user_id=actor or rec.get("decided_by") or rec.get("requester_user_id") or 0,
            operator_id=actor or rec.get("decided_by") or 0,
            detail=detail)
    except Exception as e:  # noqa: BLE001 - audit failure must not block the workflow
        log.warning(f"reopen approval audit failed: {e}")


def request(repo_key: str, issue_number, *, requester_session_key: str = "",
            requester_user_id: str = "", owner_user_id: str = "", reason: str = "") -> dict:
    _ensure_table()
    now = _now()
    db, db_lock = _db()
    with db_lock:
        c = db.cursor()
        c.execute(
            f"SELECT request_id, repo_key, issue_number, requester_session_key, "
            f"requester_user_id, owner_user_id, status, reason, created_at, expires_at, "
            f"decided_at, decided_by, consumed_at, execution_result, execution_detail, "
            f"updated_at FROM {_TABLE} WHERE repo_key=? AND issue_number=? "
            f"AND status=? ORDER BY created_at DESC LIMIT 1",
            (repo_key, issue_number, STATUS_PENDING))
        pending = c.fetchone()
        if pending and int(pending[9] or 0) > now:
            rec = _row_to_dict(pending)
            rec["reused"] = True
            return rec
        if pending:
            c.execute(f"UPDATE {_TABLE} SET status=?, updated_at=? WHERE request_id=?",
                      (STATUS_EXPIRED, now, pending[0]))
            db.commit()
        c.execute(
            f"SELECT created_at FROM {_TABLE} WHERE repo_key=? AND issue_number=? "
            f"ORDER BY created_at DESC LIMIT 1",
            (repo_key, issue_number))
        last = c.fetchone()
        if last and now - int(last[0] or 0) < RATE_LIMIT_SECONDS:
            raise ReopenApprovalError(
                "reopen_rate_limited",
                f"Issue #{issue_number} 的 reopen 审批请求过于频繁（{RATE_LIMIT_SECONDS}s 内仅允许 1 次），"
                "请等待上一次请求结束或过期后重试。",
                status=429,
                retry_after=RATE_LIMIT_SECONDS - (now - int(last[0] or 0)))
        request_id = uuid.uuid4().hex
        expires_at = now + TTL_SECONDS
        c.execute(
            f"INSERT INTO {_TABLE} (request_id, repo_key, issue_number, "
            f"requester_session_key, requester_user_id, owner_user_id, status, reason, "
            f"created_at, expires_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (request_id, repo_key, issue_number, requester_session_key,
             requester_user_id, owner_user_id, STATUS_PENDING, reason,
             now, expires_at, now))
        db.commit()
        rec = _row_to_dict(c.execute(
            f"SELECT request_id, repo_key, issue_number, requester_session_key, "
            f"requester_user_id, owner_user_id, status, reason, created_at, expires_at, "
            f"decided_at, decided_by, consumed_at, execution_result, execution_detail, "
            f"updated_at FROM {_TABLE} WHERE request_id=?",
            (request_id,)).fetchone())
    rec["reused"] = False
    _audit("request", rec, actor=requester_user_id)
    return rec


def _window_count(repo_key: str, issue_number, now: int) -> int:
    db, db_lock = _db()
    with db_lock:
        row = db.cursor().execute(
            f"SELECT COUNT(*) FROM {_TABLE} WHERE repo_key=? AND issue_number=? "
            f"AND status=? AND consumed_at>=?",
            (repo_key, issue_number, STATUS_APPROVED, now - WINDOW_SECONDS)).fetchone()
    return int((row or [0])[0] or 0)


def decide(request_id: str, approver_id: str, approve: bool) -> dict:
    rec = get_request(request_id)
    if not rec:
        raise ReopenApprovalError("reopen_approval_not_found", "审批请求不存在。", status=404)
    if rec["status"] == STATUS_EXPIRED:
        raise ReopenApprovalError(
            "reopen_approval_expired", "审批请求已过期，Issue 保持 closed。", status=410,
            approved=False)
    if rec["status"] != STATUS_PENDING:
        out = dict(rec)
        out["already_decided"] = True
        out["approved"] = rec["status"] == STATUS_APPROVED
        return out
    now = _now()
    if approve:
        count = _window_count(rec["repo_key"], rec["issue_number"], now)
        if count >= WINDOW_LIMIT:
            _audit("threshold_exceeded", rec, actor=approver_id,
                   window_seconds=WINDOW_SECONDS, count=count)
            raise ReopenApprovalError(
                "reopen_threshold_exceeded",
                f"Issue #{rec['issue_number']} 在 {WINDOW_SECONDS // 60} 分钟内 reopen 次数已达阈值，"
                "本次已拒绝并告警，请人工核查是否存在关-开循环。",
                status=429, alert=True, window_seconds=WINDOW_SECONDS, count=count)
    status = STATUS_APPROVED if approve else STATUS_DENIED
    db, db_lock = _db()
    with db_lock:
        c = db.cursor()
        cur = c.execute(
            f"UPDATE {_TABLE} SET status=?, decided_at=?, decided_by=?, "
            f"consumed_at=?, execution_result=?, updated_at=? "
            f"WHERE request_id=? AND status=?",
            (status, now, approver_id, now if approve else 0,
             "pending" if approve else "", now, request_id, STATUS_PENDING))
        db.commit()
        consumed_rows = cur.rowcount
    if not consumed_rows:
        rec = get_request(request_id) or rec
        rec["already_decided"] = True
        rec["approved"] = rec.get("status") == STATUS_APPROVED
        return rec
    rec = get_request(request_id)
    rec["already_decided"] = False
    rec["approved"] = bool(approve)
    _audit("approve" if approve else "deny", rec, actor=approver_id)
    return rec


def mark_execution(request_id: str, result: str, detail: str = "") -> None:
    db, db_lock = _db()
    with db_lock:
        db.execute(
            f"UPDATE {_TABLE} SET execution_result=?, execution_detail=?, updated_at=? "
            f"WHERE request_id=?",
            (result, detail or "", _now(), request_id))
        db.commit()
    rec = get_request(request_id)
    if rec:
        _audit("execute", rec, actor=rec.get("decided_by") or "",
               result=result, detail=(detail or "")[:500])


def claim_execution_retry(request_id: str) -> bool:
    """原子认领失败审批的重试执行权，防止并发重试重复写上游。"""
    db, db_lock = _db()
    with db_lock:
        cur = db.execute(
            f"UPDATE {_TABLE} SET execution_result=?, updated_at=? "
            f"WHERE request_id=? AND status=? AND execution_result=?",
            ("retrying", _now(), request_id, STATUS_APPROVED, "failed"))
        db.commit()
        return cur.rowcount == 1


def expires_iso(rec: dict) -> str:
    return datetime.fromtimestamp(int(rec.get("expires_at") or 0), tz=timezone.utc).isoformat()