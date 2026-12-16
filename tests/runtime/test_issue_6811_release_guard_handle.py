"""Issue #6811：release guard 只读查询在 MySQL 后端下必须用游标协议取句柄。

`_runtime_read` 选出的包装/未包装连接没有 `.execute`，仅 `cursor().execute`
可用；回调里直调 `conn.execute` 会抛 `'Connection' object has no attribute
'execute'`，被 fail-open 捕获后跨单写守卫被静默关闭。各用例分别守住：
- own_dsn=true（MySQL 路由）且句柄只有 `cursor().execute` 时查询成功、不进入 fail-open；
- 同源句柄的 issue 卡存在性探测同样走游标协议；
- 守卫恢复后越单写不再放行（reason 命中 target，且有 reason_hint）；
- fail-open 以 ERROR 上报并计入指标，避免降级无声；
- 跨单审计在 cursor-only 句柄下写入成功且只提交一次；
- 审计缺列回退时先回滚、另取游标写旧列，而非复用已报错的游标。
"""
import logging

import pytest

from src.domains.runtime.vcs import release_guard
from src.kernel import db_registry
from src.kernel import release_guard_metrics as rgm
from src.kernel import session_manager as sm


class _NullLock:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _CursorOnlyCursor:
    """只有 execute/fetchone/close 的游标；按 SQL 返回预置结果。"""

    def __init__(self, conn):
        self._conn = conn
        self._rows = []
        self.closed = False

    def execute(self, sql, params=None):
        self._conn.executed.append((sql, params))
        if "INSERT INTO" in sql:
            if "source_repo_key" in sql and self._conn.fail_new_columns:
                raise RuntimeError("no such column: source_repo_key")
            self._conn.inserted.append((sql, params))
            self._rows = []
        elif "agent_tasks" in sql and "issue_id" in sql:
            self._rows = [("#6811",)]
        elif "repo_key" in sql and "agent_tasks" in sql:
            self._rows = [("o/r",)]
        elif " FROM issue " in sql or " FROM issue" in sql:
            self._rows = [(1,)]
        else:
            self._rows = []
        return self

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def close(self):
        self.closed = True


class _CursorOnlyHandle:
    """模拟 MySQL 后端拿到的连接：没有 execute，只能 cursor()。"""

    def __init__(self):
        self.executed = []
        self.cursors = []
        self.inserted = []
        self.commits = 0
        self.rollbacks = 0
        self.fail_new_columns = False

    def cursor(self, *a, **kw):
        cur = _CursorOnlyCursor(self)
        self.cursors.append(cur)
        return cur

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


@pytest.fixture
def mysql_cursor_only(monkeypatch):
    handle = _CursorOnlyHandle()
    monkeypatch.setattr(sm, "_db_path", "")  # 跳过 sqlite 只读快路径
    monkeypatch.setattr(sm, "_is_mysql_backend", lambda: True, raising=False)
    monkeypatch.setattr(db_registry, "uses_own_dsn", lambda d: d == "runtime")
    monkeypatch.setattr(db_registry, "domain_db", lambda d: handle if d == "runtime" else None)
    monkeypatch.setattr(db_registry, "domain_lock", lambda d: _NullLock())
    monkeypatch.setattr(db_registry, "warn_if_cross_domain_fallback", lambda d: None)
    return handle


def _worker_user():
    return {
        "auth_type": "session_token",
        "agent_type": "coding",
        "session_key": "t_6811",
        "repo_key": "o/r",
    }


def test_read_task_issue_id_on_cursor_only_handle_does_not_fail_open(mysql_cursor_only):
    before = release_guard._FAIL_OPEN_STATS["count"]
    assert release_guard._read_task_issue_id("t_6811") == "#6811"
    assert release_guard._FAIL_OPEN_STATS["count"] == before, "游标协议查询不得进入 fail-open"


def test_task_issue_card_exists_on_cursor_only_handle(mysql_cursor_only):
    before = release_guard._FAIL_OPEN_STATS["count"]
    assert release_guard._task_issue_card_exists("t_6811", "o/r", 6811) is True
    assert release_guard._FAIL_OPEN_STATS["count"] == before


def test_resolved_task_issue_still_blocks_mismatched_write(mysql_cursor_only):
    """守卫恢复后：任务 Issue 能解析 → 越单写判定为 target 冲突且带 reason_hint。"""
    task_issue = release_guard.resolve_session_task_issue(_worker_user())
    assert task_issue == 6811

    ok, message, reason = release_guard.check_issue_consistency(
        task_issue=task_issue, target_issue=9999,
        body="Issue #9999 属于另一条会话", operation="issues update", with_reason=True)
    assert not ok, "越单写不得静默放行"
    assert reason == release_guard.REASON_TARGET
    assert release_guard.reason_hint(reason), "409 detail 必须携带 reason_hint"


def test_fail_open_escalates_to_error_and_counts_metric(monkeypatch, caplog):
    class _Boom:
        def cursor(self):
            raise RuntimeError("Table 'grape_prod_runtime.agent_tasks' doesn't exist")

    monkeypatch.setattr(sm, "_db_path", "")
    monkeypatch.setattr(sm, "_is_mysql_backend", lambda: True, raising=False)
    monkeypatch.setattr(db_registry, "uses_own_dsn", lambda d: d == "runtime")
    monkeypatch.setattr(db_registry, "domain_db", lambda d: _Boom() if d == "runtime" else None)
    monkeypatch.setattr(db_registry, "domain_lock", lambda d: _NullLock())
    monkeypatch.setattr(db_registry, "warn_if_cross_domain_fallback", lambda d: None)

    rgm.reset_window()
    before = release_guard._FAIL_OPEN_STATS["count"]
    with caplog.at_level(logging.ERROR):
        assert release_guard._read_task_issue_id("t_6811") is None

    assert release_guard._FAIL_OPEN_STATS["count"] == before + 1
    assert rgm.fail_open_count("mysql") == 1
    records = [r for r in caplog.records
               if "release guard: task issue lookup fail-open" in r.getMessage()]
    assert records and all(r.levelno >= logging.ERROR for r in records), \
        "fail-open 必须以 ERROR 上报"


def test_audit_cross_issue_on_cursor_only_handle_writes_and_commits_once(mysql_cursor_only):
    ok = release_guard._audit_cross_issue(
        session_key="t_6811", task_issue=6811, target_issue=7000,
        operation="issues update", repo_key="o/r",
        source_repo_key="o/r", target_repo_key="o/other")
    assert ok is True
    assert mysql_cursor_only.commits == 1, "一次审计写入只提交一次"
    assert len(mysql_cursor_only.inserted) == 1
    assert "source_repo_key" in mysql_cursor_only.inserted[0][0]


def test_audit_cross_issue_legacy_fallback_rolls_back_and_uses_new_cursor(mysql_cursor_only):
    mysql_cursor_only.fail_new_columns = True
    ok = release_guard._audit_cross_issue(
        session_key="t_6811", task_issue=6811, target_issue=7000,
        operation="issues update", repo_key="o/r",
        source_repo_key="o/r", target_repo_key="o/other")
    assert ok is True
    assert mysql_cursor_only.commits == 1
    assert mysql_cursor_only.rollbacks == 1, "回退前必须回滚失败事务"
    assert len(mysql_cursor_only.inserted) == 1
    assert "source_repo_key" not in mysql_cursor_only.inserted[0][0]
    assert len(mysql_cursor_only.cursors) == 2, "回退写旧列另取游标，不复用报错游标"
