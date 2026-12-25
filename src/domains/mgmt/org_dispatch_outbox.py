from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

from src.kernel.config import log
from src.kernel.issue_ident import native_issue_number
from src.kernel.repo_key import parse_repo_key
from src.kernel.session_manager import db, db_lock

TARGET_TERMINAL_LABELS = {
    "completed": "已完成",
    "needs_review": "待人工审核",
    "failed": "失败",
    "cancelled": "已取消",
}
def _target_comment_body(row: dict) -> str:
    repo_key = str(row.get("repo_key") or "")
    status = str(row.get("target_status") or "")
    label = TARGET_TERMINAL_LABELS.get(status, status or "-")
    child = native_issue_number(row.get("child_issue_number") or "")
    issue_url = ""
    pr_url = ""
    try:
        from src.domains.mgmt import repo_web_urls

        if child:
            issue_url = repo_web_urls.issue_url(repo_key, child)
        if int(row.get("pr_number") or 0):
            pr_url = repo_web_urls.pr_url(repo_key, int(row.get("pr_number") or 0))
    except Exception:
        pass
    lines = [
        f"<!-- grape:org-dispatch:target:{row.get('target_id') or ''}:"
        f"{int(row.get('revision') or 1)} -->",
        f"**组织下派目标更新** · 批次 #{row.get('dispatch_id') or ''}",
        "",
        f"- 目标仓库：`{repo_key}`",
        f"- 状态：**{label}**",
    ]
    if child:
        link = f"[#{child}]({issue_url})" if issue_url else f"#{child}"
        lines.append(f"- 子 Issue：{link}")
    if pr_url:
        lines.append(f"- PR：{pr_url}")
    elif int(row.get("pr_number") or 0):
        lines.append(f"- PR：#{int(row.get('pr_number') or 0)}")
    err = str(row.get("error") or "").strip()
    if err.startswith("sre_failed:"):
        err = f"SRE 节点状态 {err.split(':', 1)[1]}，不影响父需求收口"
    if err:
        lines.append(f"- 备注：{err[:300]}")
    lines += ["", "> 系统自动通知；完整结果见该批次详情。"]
    return "\n".join(lines)



def _env_int(name: str, default: int) -> int:
    import os

    try:
        return max(1, int(os.environ.get(name, default) or default))
    except Exception:
        return default


def _db_now(c) -> str:
    try:
        row = c.execute("SELECT datetime('now')").fetchone()
        return str((row or [""])[0] or "")
    except Exception:
        return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _shift_db_time(value: str, **kw) -> str:
    try:
        base = datetime.strptime(str(value or ""), "%Y-%m-%d %H:%M:%S")
    except Exception:
        base = datetime.now()
    return (base - timedelta(**kw)).strftime("%Y-%m-%d %H:%M:%S")


COMMENT_OUTBOX_MAX_ATTEMPTS = _env_int("ORG_DISPATCH_COMMENT_MAX_ATTEMPTS", 6)
COMMENT_OUTBOX_INTERVAL_SECONDS = _env_int("ORG_DISPATCH_COMMENT_INTERVAL", 5)
COMMENT_OUTBOX_BACKOFF_BASE_SECONDS = _env_int("ORG_DISPATCH_COMMENT_BACKOFF_BASE", 30)
COMMENT_OUTBOX_BACKOFF_MAX_SECONDS = _env_int("ORG_DISPATCH_COMMENT_BACKOFF_MAX", 600)
COMMENT_OUTBOX_STUCK_MINUTES = _env_int("ORG_DISPATCH_COMMENT_STUCK_MINUTES", 15)
COMMENT_OUTBOX_BATCH_LIMIT = _env_int("ORG_DISPATCH_COMMENT_BATCH", 20)


def _comment_retry_at(attempts: int) -> str:
    delay = min(COMMENT_OUTBOX_BACKOFF_MAX_SECONDS,
                COMMENT_OUTBOX_BACKOFF_BASE_SECONDS * (2 ** max(0, int(attempts) - 1)))
    return (datetime.now(timezone.utc) + timedelta(seconds=delay)).strftime(
        "%Y-%m-%d %H:%M:%S")


def _mark_outbox(row: dict, status: str, *, error: str = "",
                 external_comment_id: str = "") -> None:
    attempts = int(row.get("attempts") or 0)
    next_at = _comment_retry_at(attempts) if status == "failed" else None
    with db_lock:
        c = db.cursor()
        c.execute(
            "UPDATE grape_t_org_dispatch_comment_outbox SET status=?, attempts=?, "
            "next_at=?, external_comment_id=COALESCE(NULLIF(?, ''), external_comment_id), "
            "last_error=?, updated_at=datetime('now') WHERE id=?",
            (status, attempts, next_at, external_comment_id, str(error or "")[:1000],
             str(row.get("id") or "")),
        )
        db.commit()


def drain_comment_outbox(limit: int | None = None) -> int:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    limit = COMMENT_OUTBOX_BATCH_LIMIT if limit is None else max(1, int(limit))
    stuck_before = ""
    claimed: list[dict] = []
    with db_lock:
        c = db.cursor()
        stuck_before = _shift_db_time(_db_now(c), minutes=COMMENT_OUTBOX_STUCK_MINUTES)
        c.execute(
            "SELECT id, dispatch_id, target_id, kind, revision, target_status, "
            "org_repo_key, org_issue_number, repo_key, child_issue_number, pr_number, "
            "error, status, attempts, next_at, external_comment_id, last_error "
            "FROM grape_t_org_dispatch_comment_outbox "
            "WHERE status='pending' "
            "OR (status='failed' AND (next_at IS NULL OR next_at<=?)) "
            "OR (status='sending' AND updated_at<=?) "
            "ORDER BY created_at, id LIMIT ?",
            (now, stuck_before, max(1, int(limit))),
        )
        _cols = [d[0] for d in (c.description or [])]
        for r in (c.fetchall() or []):
            row = dict(zip(_cols, r))
            c.execute(
                "UPDATE grape_t_org_dispatch_comment_outbox "
                "SET status='sending', attempts=attempts+1, updated_at=datetime('now') "
                "WHERE id=? AND (status='pending' "
                "OR (status='failed' AND (next_at IS NULL OR next_at<=?)) "
                "OR (status='sending' AND updated_at<=?))",
                (str(row["id"]), now, stuck_before),
            )
            if int(c.rowcount or 0) == 1:
                row["attempts"] = int(row.get("attempts") or 0) + 1
                claimed.append(row)
        db.commit()
    sent = 0
    for row in claimed:
        org_repo_key = str(row.get("org_repo_key") or "")
        org_issue = native_issue_number(row.get("org_issue_number") or "")
        if not org_repo_key or not org_issue:
            _mark_outbox(row, "dead", error="invalid org repo/issue")
            from src.kernel import org_metrics
            org_metrics.observe_comment_outbox("dead", int(row.get("attempts") or 0))
            continue
        try:
            from src.domains.mgmt.user.db import get_repo_bot_token

            token = get_repo_bot_token(org_repo_key) or ""
        except Exception as exc:
            token = ""
            log.warning(f"org-dispatch comment: load token failed repo={org_repo_key}: {exc}")
        if not token:
            _mark_outbox(row, "failed", error="NO_BOT_TOKEN")
            from src.kernel import org_metrics
            org_metrics.observe_comment_outbox("failed", int(row.get("attempts") or 0))
            continue
        try:
            from src.domains.runtime.public import VcsApiClient

            provider, owner, name = parse_repo_key(org_repo_key)
            body = _target_comment_body(row)
            resp = VcsApiClient(provider, token, owner, name).post_issue_comment(
                org_issue, body)
            if isinstance(resp, dict) and resp.get("error"):
                raise RuntimeError(str(resp.get("error")))
            ext_id = ""
            if isinstance(resp, dict):
                ext_id = str(resp.get("id") or resp.get("note_id") or "")
            _mark_outbox(row, "sent", external_comment_id=ext_id)
            from src.kernel import org_metrics
            org_metrics.observe_comment_outbox("sent", int(row.get("attempts") or 0))
            sent += 1
        except Exception as exc:
            log.warning(f"org-dispatch comment send failed dispatch={row.get('dispatch_id')} "
                        f"target={row.get('target_id')}: {exc}")
            attempts = int(row.get("attempts") or 0)
            _outbox_result = "dead" if attempts >= COMMENT_OUTBOX_MAX_ATTEMPTS else "failed"
            _mark_outbox(row, _outbox_result, error=str(exc))
            from src.kernel import org_metrics
            org_metrics.observe_comment_outbox(_outbox_result, attempts)
    try:
        with db_lock:
            c = db.cursor()
            _backlog = c.execute(
                "SELECT COUNT(*) FROM grape_t_org_dispatch_comment_outbox "
                "WHERE status IN ('pending','failed','sending')"
            ).fetchone()
        from src.kernel import org_metrics
        org_metrics.set_comment_outbox_backlog(int((_backlog or [0])[0] or 0))
    except Exception as _be:
        log.warning(f"org-dispatch comment: backlog metric failed: {_be}")
    return sent


async def org_dispatch_comment_loop() -> None:
    log.info(f"Org dispatch comment outbox started (interval={COMMENT_OUTBOX_INTERVAL_SECONDS}s)")
    while True:
        await asyncio.sleep(COMMENT_OUTBOX_INTERVAL_SECONDS)
        try:
            await asyncio.to_thread(drain_comment_outbox)
        except Exception as exc:
            log.warning(f"org-dispatch comment outbox error: {exc}")

