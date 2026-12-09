"""Issue #5444: MySQL 端部分唯一索引不得降级为全列唯一索引。

覆盖：
- idx_chat_conv_repo_issue → 生成列 conv_dedupe_key + 该列上的唯一索引；
- 其它带 WHERE 的 UNIQUE 索引 → 跳过并 WARNING，不创建全列唯一索引；
- 非唯一索引的 WHERE（降级无害）仍正常创建；
- 存量旧全列唯一索引 → 不在启动期贸然 DROP，提示用迁移 010。
"""
import logging
from unittest.mock import MagicMock

import pytest

import src.kernel.mysql_compat as mc


class _Raw:
    def __init__(self, fetchone=None, fetchall=None):
        self.executed = []
        self._fetchone = list(fetchone or [])
        self._fetchall = list(fetchall or [])

    def execute(self, sql, params=None):
        self.executed.append((sql, params))

    def fetchone(self):
        return self._fetchone.pop(0) if self._fetchone else None

    def fetchall(self):
        return self._fetchall.pop(0) if self._fetchall else []


def _cursor(raw):
    db = mc.MySQLCompatDB(host="h")
    db._raw_cursor = MagicMock(return_value=raw)
    return db.cursor()


def _ddl(raw):
    return [sql for sql, _ in raw.executed
            if sql.strip().upper().startswith(("ALTER", "CREATE"))]


def test_chat_partial_unique_uses_generated_column():
    raw = _Raw(fetchone=[(0,)], fetchall=[[]])
    cur = _cursor(raw)
    cur.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_chat_conv_repo_issue "
        "ON chat_conversations (user_id, repo_key, issue_number, conv_type) "
        "WHERE issue_number > 0 AND repo_key != '' AND conv_type = 'task'")

    ddl = _ddl(raw)
    assert any("ADD COLUMN" in s and mc.CHAT_CONV_DEDUPE_COLUMN in s for s in ddl), ddl
    assert any("GENERATED ALWAYS AS" in s for s in ddl), ddl
    create = [s for s in ddl if s.startswith("CREATE UNIQUE INDEX")]
    assert create == [
        f"CREATE UNIQUE INDEX `idx_chat_conv_repo_issue` ON `chat_conversations` "
        f"(`{mc.CHAT_CONV_DEDUPE_COLUMN}`)"]
    # 绝不生成覆盖 4 列的全列唯一索引
    assert all("user_id, repo_key" not in s for s in ddl)


def test_chat_partial_unique_is_idempotent_when_already_converged():
    raw = _Raw(fetchone=[(1,)], fetchall=[[(mc.CHAT_CONV_DEDUPE_COLUMN,)]])
    cur = _cursor(raw)
    cur.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_chat_conv_repo_issue "
        "ON chat_conversations (user_id, repo_key, issue_number, conv_type) "
        "WHERE issue_number > 0 AND repo_key != '' AND conv_type = 'task'")
    assert _ddl(raw) == []


def test_chat_existing_full_unique_is_not_dropped_at_startup(caplog):
    raw = _Raw(fetchone=[(1,)],
               fetchall=[[("user_id",), ("repo_key",), ("issue_number",), ("conv_type",)]])
    cur = _cursor(raw)
    with caplog.at_level(logging.WARNING):
        cur.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_chat_conv_repo_issue "
            "ON chat_conversations (user_id, repo_key, issue_number, conv_type) "
            "WHERE issue_number > 0 AND repo_key != '' AND conv_type = 'task'")
    assert _ddl(raw) == []
    assert "010_chat_conv_partial_unique_mysql" in caplog.text


def test_other_partial_unique_is_skipped_with_warning(caplog):
    raw = _Raw()
    cur = _cursor(raw)
    with caplog.at_level(logging.WARNING):
        cur.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_active_email "
            "ON grape_accounts (email) WHERE status IN (1, 3)")
    assert raw.executed == []
    assert "skip partial unique index" in caplog.text
    assert "uq_active_email" in caplog.text


def test_non_unique_partial_index_still_created():
    raw = _Raw(fetchone=[(0,), ("text",)])
    cur = _cursor(raw)
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_partial ON users (name) WHERE name <> ''")
    create = [s for s in _ddl(raw)]
    assert create, create
    assert "CREATE INDEX" in create[0]
    assert "UNIQUE" not in create[0]
    assert "`name`(191)" in create[0]