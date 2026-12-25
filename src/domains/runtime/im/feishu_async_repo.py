"""feishu_async 裸 SQL 仓储函数（Issue #7360 结构债最小切口）。

只承载 SQL 原文与显式参数，锁、提交与异常降级仍留在 feishu_async 的调用点。
"""

from __future__ import annotations


def disable_bot(c, app_id):
    c.execute(
        "UPDATE global_im_bot_config SET is_active=0, lease_token=NULL, "
        "lease_expires_at=NULL, lease_owner=NULL, lease_acquired_at=NULL "
        "WHERE bot_app_id=?", (app_id,))
    return c.rowcount


def select_lease_token(c, app_id):
    c.execute(
        "SELECT lease_token FROM global_im_bot_config WHERE bot_app_id=?",
        (app_id,))
    return c.fetchone()


def select_user_chat_bot_secrets(c):
    c.execute(
        "SELECT im_app_id, im_app_secret FROM chat_agent_session "
        "WHERE im_app_id!='' AND im_app_secret!='' AND user_id IS NOT NULL "
        "AND user_id NOT IN ('', '0') AND (repo_key='' OR repo_key IS NULL)"
    )
    return c.fetchall()


def select_active_bot_configs(c):
    c.execute("SELECT bot_app_id, bot_type FROM global_im_bot_config WHERE is_active=1")
    return c.fetchall()


def select_chat_bot_secret(c, bot_app_id):
    c.execute(
        "SELECT im_app_secret FROM chat_agent_session WHERE im_app_id=? "
        "AND im_app_secret!='' AND (repo_key='' OR repo_key IS NULL) LIMIT 1",
        (bot_app_id,))
    return c.fetchone()


def select_devops_bot_secret(c, bot_app_id):
    c.execute(
        "SELECT im_app_secret FROM devops_agent_session WHERE im_app_id=? "
        "AND im_app_secret!='' LIMIT 1", (bot_app_id,))
    return c.fetchone()


def select_bot_config(c, bot_app_id):
    c.execute(
        "SELECT bot_app_id FROM global_im_bot_config WHERE bot_app_id=?",
        (bot_app_id,))
    return c.fetchone()


def insert_bot_config(c, bot_app_id, bot_type):
    c.execute(
        "INSERT OR IGNORE INTO global_im_bot_config (bot_app_id, bot_type, is_active) "
        "VALUES (?, ?, 1)",
        (bot_app_id, bot_type),
    )


__all__ = [
    "disable_bot",
    "insert_bot_config",
    "select_active_bot_configs",
    "select_bot_config",
    "select_chat_bot_secret",
    "select_devops_bot_secret",
    "select_lease_token",
    "select_user_chat_bot_secrets",
]