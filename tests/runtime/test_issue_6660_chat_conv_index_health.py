"""Issue #6660：chat_conversations 防重索引形态判据 + 索引健康告警事件。

判据是「索引列序 + 生成列存在性」两个事实的组合，四形态必须分开判——把旧的
四列全列唯一索引误判成健康，等于本 Issue 的防线整体失效（B 项白做），
故用纯函数 seam 锁住判据本身。
"""
import os

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.domains.runtime.migrations import chat_conv_index_health as h


def test_expected_shape_is_healthy():
    assert h.classify_index_state(["conv_dedupe_key"], True) == h.STATE_OK


def test_legacy_full_column_unique_is_unhealthy():
    assert (h.classify_index_state(
        ["user_id", "repo_key", "issue_number", "conv_type"], True)
        == h.STATE_LEGACY_FULL_UNIQUE)


def test_missing_index_and_half_migrated_column():
    assert h.classify_index_state([], False) == h.STATE_INDEX_MISSING
    # 生成列已加但索引没建 = 迁移做了一半，仍不健康
    assert h.classify_index_state([], True) == h.STATE_INDEX_MISSING
    assert (h.classify_index_state(["conv_dedupe_key"], False)
            == h.STATE_DEDUPE_COLUMN_MISSING)


def test_unrecognised_shape_is_mismatch_not_healthy():
    # 任何非目标形态都不得判健康：mysql_compat 放宽/漂移时也要被这条抓住
    assert (h.classify_index_state(["user_id", "conv_dedupe_key"], True)
            == h.STATE_INDEX_SHAPE_MISMATCH)


def test_sqlite_is_skipped_not_reported_unhealthy():
    """SQLite 部分索引本就正确：既不算健康也不算不健康（不制造误报）。"""
    report = h.check_chat_conv_index_health()
    assert report["backend"] == "sqlite"
    assert report["state"] == h.STATE_SKIPPED
    assert report["healthy"] is None


class _FakeCur:
    def __init__(self, cols, has_col):
        self._cols, self._has_col = cols, has_col

    def execute(self, sql, params=()):
        # 两条查询共用同一游标：索引列序 / 生成列计数各一次
        self._sql = sql

    def fetchall(self):
        return [(c,) for c in self._cols]

    def fetchone(self):
        return (1 if self._has_col else 0,)


class _FakeConn:
    def __init__(self, cols, has_col):
        self._cur = _FakeCur(cols, has_col)

    def cursor(self):
        return self._cur


def _mysql(monkeypatch, cols, has_col):
    from src.kernel import session_manager as sm
    monkeypatch.setattr(sm, "_is_mysql_backend", lambda: True)
    return h.check_chat_conv_index_health(_FakeConn(cols, has_col))


def test_mysql_legacy_index_is_reported_unhealthy(monkeypatch):
    """MySQL 读取路径（CI 不连 MySQL）：读到的旧四列索引必须判不健康且不抛异常。"""
    report = _mysql(monkeypatch, ["user_id", "repo_key", "issue_number", "conv_type"], True)
    assert report["backend"] == "mysql"
    assert report["state"] == h.STATE_LEGACY_FULL_UNIQUE
    assert report["healthy"] is False


def test_mysql_expected_index_is_reported_healthy(monkeypatch):
    report = _mysql(monkeypatch, ["conv_dedupe_key"], True)
    assert report["state"] == h.STATE_OK
    assert report["healthy"] is True