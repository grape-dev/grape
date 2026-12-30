"""Issue #7130：空仓库 autopilot 任务 created_by 回填迁移的存量形态覆盖。

迁移要处理的是补列前的历史行：空 repo_key + created_by 缺失（'' / 0 / NULL）。
有仓库的行即使 created_by 为空也靠仓库归属可达，不能被本迁移改动。
"""
import sqlite3

from src.domains.mgmt.migrations.autopilot_orphan_task_owner import (
    backfill_orphan_created_by,
    count_orphans,
)

_DDL = """
CREATE TABLE autopilot_tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    repo_key TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    created_by TEXT DEFAULT ''
)
"""


def _db():
    conn = sqlite3.connect(":memory:")
    conn.executescript(_DDL)
    return conn


def _insert(conn, name, repo_key, created_by, enabled=1):
    conn.execute(
        "INSERT INTO autopilot_tasks (name, repo_key, created_by, enabled) "
        "VALUES (?,?,?,?)", (name, repo_key, created_by, enabled))
    conn.commit()


def test_orphan_rows_are_adopted_by_earliest_autopilot_operator():
    conn = _db()
    _insert(conn, "normal", "gitcode:alice/repo", "u-alice")
    _insert(conn, "empty-created-by", "", "")
    _insert(conn, "zero-created-by", "", "0")
    _insert(conn, "null-created-by", "", None)
    # 有仓库但 created_by 空：靠仓库归属可达，不应被认领改写
    _insert(conn, "repo-without-owner", "gitcode:alice/repo", "")

    before, after, disabled = backfill_orphan_created_by(conn.cursor())

    assert (before, after, disabled) == (3, 0, 0)
    assert count_orphans(conn.cursor()) == 0
    owners = dict(conn.execute("SELECT name, created_by FROM autopilot_tasks"))
    assert owners["empty-created-by"] == owners["zero-created-by"] == \
        owners["null-created-by"] == "u-alice"
    assert owners["repo-without-owner"] == ""


def test_no_operator_disables_orphans_instead_of_running_unowned():
    conn = _db()
    _insert(conn, "orphan-a", "", "")
    _insert(conn, "orphan-b", "", "0")

    before, after, disabled = backfill_orphan_created_by(conn.cursor())

    assert (before, after, disabled) == (2, 2, 2)
    assert conn.execute(
        "SELECT COUNT(*) FROM autopilot_tasks WHERE enabled=0").fetchone()[0] == 2


def test_repeat_run_is_a_no_write():
    conn = _db()
    _insert(conn, "normal", "gitcode:alice/repo", "u-alice")
    _insert(conn, "orphan", "", "")

    assert backfill_orphan_created_by(conn.cursor()) == (1, 0, 0)
    assert backfill_orphan_created_by(conn.cursor()) == (0, 0, 0)