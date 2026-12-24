from __future__ import annotations

from fastapi import HTTPException

from src.kernel.config import log


def cancel_issue_core(issue_id: int, *, user_id: int | None = None) -> dict:
    from src.kernel.owner_db import db_pair

    db, db_lock = db_pair("runtime")

    with db_lock:
        c = db.cursor()
        c.execute(
            "SELECT user_id, status, repo_key, issue_number FROM issue WHERE id=?",
            (issue_id,))
        row = c.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail={"code": 404, "message": "需求不存在"})
        # 第二段：归属（存在才判权限；403 并说明缺失何种权限）。
        # D105 口径同 change_issue_status：JWT 的 user["id"] 是 str，MySQL 行是 int。
        if user_id is not None and str(row[0]) not in (str(user_id), "0"):
            raise HTTPException(status_code=403, detail={
                "code": 403, "message": "无权操作该需求：仅需求本人可取消"})
        status, repo_key, issue_number = row[1], row[2], row[3]
        issue_key = f"#{issue_number}" if issue_number else ""
        from src.domains.runtime.routes.issues import _cancel_issue_agents
        from src.domains.runtime.issues_center import cancel_issue_rows

        if status == "cancelled":
            # Issue #1741：主卡已是 cancelled 时仍对同一需求的历史多行做幂等收口，
            # 防止残留 awaiting_input 行继续出现在待澄清列表；并同步终止其残留 agent_tasks。
            if repo_key and issue_number:
                _cancel_issue_agents(c, repo_key, issue_key)
                cancel_issue_rows(c, repo_key, issue_number)
                db.commit()
            return {"ok": True, "already_cancelled": True}
        if status == "completed":
            raise HTTPException(status_code=400, detail={"code": 400, "message": "已完成需求不可取消"})
        cancelled_agents = _cancel_issue_agents(c, repo_key, issue_key) if issue_key else 0
        # Issue #1741：同一 repo_key+issue_number 的历史多行全量幂等取消，
        # 避免只改单行时同需求其它行仍停留在待澄清列表；已完成/已取消行保持终态不受影响。
        if repo_key and issue_number:
            cancel_issue_rows(c, repo_key, issue_number)
        else:
            c.execute(
                "UPDATE issue SET status='cancelled', completed_reason='user_cancelled', "
                "completed_at=datetime('now') WHERE id=?",
                (issue_id,),
            )
        db.commit()
    log.info(f"Issue #{issue_id} cancelled (agents={cancelled_agents}, via_dispatch={user_id is None})")
    return {"ok": True, "issue_id": issue_id, "status": "cancelled",
            "agents_cancelled": cancelled_agents}