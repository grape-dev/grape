"""Issue #5444 迁移 010 的纯逻辑测试（状态化 fake MySQL 连接，不连真库）。

覆盖：旧全列唯一索引 → 生成列唯一索引；重复执行幂等；任务键重复时显式失败；
回滚前置（重复 general 行）拒绝；无重复时回滚恢复 4 列全列唯一索引。
"""
import importlib.util
import os

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
_MIG = os.path.join(ROOT, "scripts", "migrations",
                    "010_chat_conv_partial_unique_mysql.py")


def _load():
    spec = importlib.util.spec_from_file_location("mig_010_chat_conv", _MIG)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


mig = _load()


class _FakeConn:
    def __init__(self, columns=(), index_cols=None, task_dups=None, full_dups=None):
        self.columns = set(columns)
        self.index_cols = list(index_cols or [])
        self.task_dups = list(task_dups or [])
        self.full_dups = list(full_dups or [])
        self.ddl = []
        self._last = []
        self._last_one = None

    def execute(self, sql, params=()):
        up = sql.strip().upper()
        self.ddl.append(sql)
        if "INFORMATION_SCHEMA.COLUMNS" in up:
            if "COUNT(*)" in up:
                self._last_one = (1 if mig.DEDUPE_COL in self.columns else 0,)
            else:
                self._last_one = None
            self._last = []
        elif "INFORMATION_SCHEMA.STATISTICS" in up:
            self._last = [(c,) for c in self.index_cols]
            self._last_one = (len(self.index_cols),)
        elif up.startswith("ALTER TABLE") and "ADD COLUMN" in up:
            self.columns.add(mig.DEDUPE_COL)
            self._last = []
        elif up.startswith("ALTER TABLE") and "DROP INDEX" in up:
            self.index_cols = []
            self._last = []
        elif up.startswith("ALTER TABLE") and "DROP COLUMN" in up:
            self.columns.discard(mig.DEDUPE_COL)
            self._last = []
        elif up.startswith("CREATE UNIQUE INDEX"):
            if "CONV_DEDUPE_KEY" in up:
                self.index_cols = [mig.DEDUPE_COL]
            else:
                self.index_cols = list(mig.FULL_COLS)
            self._last = []
        elif "HAVING COUNT(*) > 1" in up:
            self._last = self.task_dups if "ISSUE_NUMBER > 0" in up else self.full_dups
        elif "GET_LOCK" in up:
            self._last_one = (1,)
            self._last = []
        else:
            self._last = []
            self._last_one = None
        return self

    def fetchone(self):
        return self._last_one

    def fetchall(self):
        return list(self._last)

    def commit(self):
        pass

    def sql(self):
        return "\n".join(self.ddl)


@pytest.fixture(autouse=True)
def _mysql(monkeypatch):
    monkeypatch.setattr(mig, "_is_mysql", lambda conn: True)


def test_apply_converts_old_full_unique_to_generated_column():
    conn = _FakeConn(columns=["user_id", "repo_key", "issue_number", "conv_type"],
                     index_cols=list(mig.FULL_COLS))
    report = mig.apply(conn)
    assert report["changed"] is True
    assert conn.index_cols == [mig.DEDUPE_COL]
    assert mig.DEDUPE_COL in conn.columns
    sql = conn.sql()
    assert "DROP INDEX" in sql
    assert "GENERATED ALWAYS AS" in sql
    assert "CREATE UNIQUE INDEX" in sql
    assert "user_id, repo_key, issue_number, conv_type" not in sql.split(
        "CREATE UNIQUE INDEX")[-1]


def test_apply_is_idempotent_after_conversion():
    conn = _FakeConn(columns=[mig.DEDUPE_COL], index_cols=[mig.DEDUPE_COL])
    report = mig.apply(conn)
    assert report["changed"] is False
    assert conn.index_cols == [mig.DEDUPE_COL]
    assert "ALTER TABLE" not in conn.sql()
    assert "CREATE UNIQUE INDEX" not in conn.sql()


def test_apply_refuses_on_duplicate_task_keys():
    conn = _FakeConn(columns=["user_id"], index_cols=list(mig.FULL_COLS),
                     task_dups=[("u", "r", 1, "task", 2)])
    with pytest.raises(RuntimeError, match="重复的任务会话业务键"):
        mig.apply(conn)
    assert "DROP INDEX" not in conn.sql()


def test_rollback_refuses_when_general_rows_duplicate():
    conn = _FakeConn(columns=[mig.DEDUPE_COL], index_cols=[mig.DEDUPE_COL],
                     full_dups=[("u", "r", 0, "general", 2)])
    with pytest.raises(RuntimeError, match="回滚前置条件不满足"):
        mig.rollback(conn)
    assert conn.index_cols == [mig.DEDUPE_COL]
    assert mig.DEDUPE_COL in conn.columns


def test_rollback_restores_full_unique_index():
    conn = _FakeConn(columns=[mig.DEDUPE_COL], index_cols=[mig.DEDUPE_COL])
    report = mig.rollback(conn)
    assert report["changed"] is True
    assert conn.index_cols == list(mig.FULL_COLS)
    assert mig.DEDUPE_COL not in conn.columns
    assert "DROP COLUMN" in conn.sql()


def test_apply_rejects_non_mysql(monkeypatch):
    monkeypatch.setattr(mig, "_is_mysql", lambda conn: False)
    with pytest.raises(RuntimeError, match="只支持 MySQL"):
        mig.apply(_FakeConn())