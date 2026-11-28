"""接管 review 的“二次批准”台账（P0-3/B′）。

为什么单独一张表：
  coding 节点（tko_）调用 review-pass 时不能直接改 issue 状态，只能创建一条
  pending approval；必须由用户级凭据（JWT / grape_）在有效期内批准后才执行
  `_review_pass` / `_review_reject`。这样 coding 无法自审，qa-only 只是兜底而非
  唯一防线。

边界：
  - 表归 runtime 域；单库/三库都走 `db_pair("runtime")`。
  - 记录只存审批上下文，不存 token/PAT。
  - `ensure_table()` 幂等；新装库由 schema DDL 建，存量库由迁移/懒建兜底。
"""
from __future__ import annotations

import secrets
import time
from typing import Any

from src.kernel.config import log

TABLE = "issue_review_approvals"
TTL_SECONDS = 30 * 60

DDL = f"""
CREATE TABLE IF NOT EXISTS {TABLE} (
    id                VARCHAR(64) PRIMARY KEY,
    repo_key          VARCHAR(255) NOT NULL,
    issue_id          VARCHAR(64) NOT NULL DEFAULT '',
    issue_number      VARCHAR(32) NOT NULL DEFAULT '',
    task_id           VARCHAR(64) NOT NULL DEFAULT '',
    session_key       VARCHAR(128) NOT NULL DEFAULT '',
    agent_type        VARCHAR(32) NOT NULL DEFAULT '',
    requested_by      VARCHAR(36) NOT NULL DEFAULT '0',
    target            VARCHAR(16) NOT NULL DEFAULT 'processing',
    evidence          MEDIUMTEXT,
    pr_number         INTEGER NOT NULL DEFAULT 0,
    status            VARCHAR(16) NOT NULL DEFAULT 'pending',
    decided_by        VARCHAR(36) NOT NULL DEFAULT '0',
    decided_at        INTEGER NOT NULL DEFAULT 0,
    reason            MEDIUMTEXT,
    created_at        INTEGER NOT NULL DEFAULT 0,
    expires_at        INTEGER NOT NULL DEFAULT 0,
    updated_at        TEXT DEFAULT ''
)
"""

_PENDING = "pending"
_APPROVED = "approved"
_REJECTED = "rejected"
_EXPIRED = "expired"
_DECIDING = "deciding"
_FAILED = "failed"


def _db():
    from src.kernel.owner_db import db_pair

    return db_pair("runtime")


def ensure_table() -> None:
    """幂等建表（迁移/单测兜底；生产由 schema + 迁移先建）。"""
    db, lock = _db()
    with lock:
        db.cursor().execute(DDL)
        db.commit()


def _row(row, cols) -> dict[str, Any] | None:
    if not row:
        return None
    return {k: row[i] for i, k in enumerate(cols)}


_COLS = ("id", "repo_key", "issue_id", "issue_number", "task_id", "session_key",
         "agent_type", "requested_by", "target", "evidence", "pr_number", "status",
         "decided_by", "decided_at", "reason", "created_at", "expires_at")


def _select_by_id(cursor, approval_id: str) -> dict[str, Any] | None:
    cursor.execute(
        f"SELECT {','.join(_COLS)} FROM {TABLE} WHERE id=? LIMIT 1", (approval_id,))
    return _row(cursor.fetchone(), _COLS)


def get(approval_id: str) -> dict[str, Any] | None:
    ensure_table()
    db, lock = _db()
    with lock:
        return _select_by_id(db.cursor(), approval_id)


def create(*, repo_key: str, issue_id: str, issue_number: str, task_id: str,
           session_key: str, agent_type: str, requested_by: str, target: str,
           evidence: str = "", pr_number: int = 0) -> dict[str, Any]:
    """创建 pending approval；同一 issue 已有未过期 pending 时幂等返回旧条目。"""
    ensure_table()
    now = int(time.time())
    db, lock = _db()
    with lock:
        c = db.cursor()
        c.execute(
            f"SELECT {','.join(_COLS)} FROM {TABLE} "
            "WHERE repo_key=? AND issue_number=? AND status=? AND expires_at>? "
            "ORDER BY created_at DESC LIMIT 1",
            (repo_key, issue_number, _PENDING, now))
        old = _row(c.fetchone(), _COLS)
        if old:
            return {**old, "reused": True}
        _id = secrets.token_hex(16)
        c.execute(
            f"INSERT INTO {TABLE} (id, repo_key, issue_id, issue_number, task_id, "
            "session_key, agent_type, requested_by, target, evidence, pr_number, "
            "status, created_at, expires_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (_id, repo_key, str(issue_id), str(issue_number), task_id, session_key,
             agent_type, str(requested_by), target, evidence, int(pr_number),
             _PENDING, now, now + TTL_SECONDS))
        db.commit()
    log.info("review approval created id=%s repo=%s issue=%s target=%s",
             _id, repo_key, issue_number, target)
    created = get(_id) or {}
    return {**created, "reused": False}


def list_for_issue(repo_key: str, issue_number: str, *, limit: int = 20) -> list[dict[str, Any]]:
    ensure_table()
    db, lock = _db()
    with lock:
        c = db.cursor()
        c.execute(
            f"SELECT {','.join(_COLS)} FROM {TABLE} WHERE repo_key=? AND issue_number=? "
            "ORDER BY created_at DESC LIMIT ?", (repo_key, str(issue_number), int(limit)))
        out: list[dict[str, Any]] = []
        for r in c.fetchall():
            item = _row(r, _COLS)
            if item:
                out.append(item)
        return out


def mark_deciding(approval_id: str, *, now: int | None = None) -> dict[str, Any] | None:
    """CAS pending → deciding；过期/已决策/不存在返回 None。"""
    ensure_table()
    _now = int(now if now is not None else time.time())
    db, lock = _db()
    with lock:
        c = db.cursor()
        row = _select_by_id(c, approval_id)
        if not row or row["status"] != _PENDING:
            return None
        if int(row["expires_at"] or 0) <= _now:
            c.execute(f"UPDATE {TABLE} SET status=?, updated_at=datetime('now') WHERE id=?",
                      (_EXPIRED, approval_id))
            db.commit()
            return None
        c.execute(f"UPDATE {TABLE} SET status=? WHERE id=? AND status=?",
                  (_DECIDING, approval_id, _PENDING))
        if c.rowcount != 1:
            return None
        db.commit()
        return {**row, "status": _DECIDING}


def finalize(approval_id: str, *, status: str, decided_by: str, reason: str = "") -> None:
    ensure_table()
    db, lock = _db()
    with lock:
        c = db.cursor()
        c.execute(
            f"UPDATE {TABLE} SET status=?, decided_by=?, decided_at=?, reason=?, "
            "updated_at=datetime('now') WHERE id=?",
            (status, str(decided_by), int(time.time()), reason or "", approval_id))
        db.commit()
    log.info("review approval finalized id=%s status=%s by=%s", approval_id, status, decided_by)