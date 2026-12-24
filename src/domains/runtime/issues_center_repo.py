"""issues_center 裸 SQL 仓储函数（Issue #7360 结构债最小切口）。

只承载 SQL 原文与显式参数，不含事务/锁/业务分支：调用点把已有游标传入，
提交、重试与降级语义仍留在 issues_center。表名等运行期标识由调用点显式传入，
与改写前的 f-string 拼接保持一致。
"""

from __future__ import annotations


def select_task_issue_info(c, task_id):
    c.execute("SELECT repo_key, issue_number, conversation_id FROM issue WHERE id=?", (task_id,))
    return c.fetchone()


def select_agent_task_ids(c, repo_key, issue_id):
    c.execute(
        "SELECT id FROM agent_tasks WHERE repo_key=? AND issue_id=? ORDER BY created_at DESC",
        (repo_key, issue_id))
    return [r[0] for r in c.fetchall()]


def select_issue_status(c, repo_key, issue_number):
    c.execute("SELECT status FROM issue WHERE repo_key=? AND issue_number=?",
              (repo_key, issue_number))
    return c.fetchone()


def select_issue_stage_status_by_id(c, issue_id):
    c.execute("SELECT stage, status FROM issue WHERE id=?", (issue_id,))
    return c.fetchone()


def select_issue_status_by_tag(c, repo_key, issue_number):
    c.execute("SELECT status FROM issue WHERE repo_key=? AND issue_number=?",
              (repo_key, issue_number))
    return c.fetchone()


def select_latest_event_title(c, repo_key, issue_id, event_types=()):
    """最新一条承载 Issue 标题的事件标题。

    ``event_types`` 限定可作标题来源的事件类型；调用方传 Issue 内容事件集，
    使运行时/派发事件（``runtime_blocked``、``skill_resolve_failed`` 等）的
    文案不会被冒用为 Issue 标题。不传则退化为「任意非空标题」。
    """
    types = tuple(str(t) for t in event_types if t)
    sql = "SELECT title FROM events WHERE repo_key=? AND issue_id=? AND title!='' "
    params = [repo_key, issue_id]
    if types:
        sql += "AND event_type IN (" + ",".join("?" * len(types)) + ") "
        params.extend(types)
    sql += "ORDER BY seq DESC LIMIT 1"
    c.execute(sql, tuple(params))
    return c.fetchone()


def select_issue_opened_payload(c, repo_key, issue_id):
    c.execute(
        "SELECT payload FROM events WHERE repo_key=? AND issue_id=? AND event_type='issue_opened' "
        "ORDER BY seq ASC LIMIT 1",
        (repo_key, issue_id))
    return c.fetchone()


def insert_external_sync_row(c, table, *, row_id, repo_key, owner, repo, provider,
                             preassigned_number, issue_number, title, body, assignee,
                             creator, scene_id, scene_name, trigger_pipeline,
                             created_at, updated_at):
    c.execute(
        f"INSERT INTO {table} "
        "(id, repo_key, owner, repo, provider, preassigned_number, issue_number, "
        " title, body, assignee, creator, scene_id, scene_name, trigger_pipeline, "
        " status, attempts, next_retry_at, last_error, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,'pending',0,0,'',?,?)",
        (row_id, repo_key, owner, repo, provider, preassigned_number, issue_number,
         title, body, assignee, creator, scene_id, scene_name,
         1 if trigger_pipeline else 0, created_at, updated_at))


def select_claimable_external_sync_rows(c, table, now, limit):
    c.execute(
        f"SELECT * FROM {table} "
        "WHERE status IN ('pending','failed') AND next_retry_at<=? "
        "ORDER BY created_at ASC, id ASC LIMIT ?", (now, int(limit)))
    cols = [d[0] for d in (c.description or [])]
    return cols, c.fetchall()


def mark_external_sync_syncing(c, table, updated_at, row_id):
    c.execute(
        f"UPDATE {table} SET status='syncing', updated_at=? "
        "WHERE id=? AND status IN ('pending','failed')",
        (updated_at, row_id))
    return c.rowcount


def mark_external_sync_failed(c, table, attempts, next_retry_at, last_error,
                              updated_at, row_id):
    c.execute(
        f"UPDATE {table} SET status='failed', attempts=?, "
        "next_retry_at=?, last_error=?, updated_at=? WHERE id=?",
        (attempts, next_retry_at, last_error, updated_at, row_id))


def mark_external_sync_synced(c, table, issue_number, updated_at, row_id):
    c.execute(
        f"UPDATE {table} SET status='synced', issue_number=?, "
        "attempts=attempts+1, last_error='', updated_at=? WHERE id=?",
        (issue_number, updated_at, row_id))


def reset_failed_external_sync(c, table, updated_at):
    c.execute(
        f"UPDATE {table} SET status='pending', next_retry_at=0, "
        "updated_at=? WHERE status='failed'", (updated_at,))
    return c.rowcount or 0


def select_external_sync_status(c, table, repo_key, issue_number):
    c.execute(
        f"SELECT status, preassigned_number, issue_number, attempts, "
        f"next_retry_at, last_error, created_at, updated_at "
        f"FROM {table} "
        "WHERE repo_key=? AND (preassigned_number=? OR issue_number=?) "
        "ORDER BY updated_at DESC LIMIT 1",
        (repo_key, issue_number, issue_number))
    return c.fetchone()


__all__ = [
    "insert_external_sync_row",
    "mark_external_sync_failed",
    "mark_external_sync_synced",
    "mark_external_sync_syncing",
    "reset_failed_external_sync",
    "select_agent_task_ids",
    "select_claimable_external_sync_rows",
    "select_external_sync_status",
    "select_issue_opened_payload",
    "select_issue_stage_status_by_id",
    "select_issue_status",
    "select_issue_status_by_tag",
    "select_latest_event_title",
    "select_task_issue_info",
]