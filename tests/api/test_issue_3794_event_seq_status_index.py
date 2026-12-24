import inspect
import sqlite3

import pytest

from src.api import db_setup

VERSION = "202611240009"
NAME = "add-agent-tasks-event-seq-status-index"
COMPOSITE = "idx_agent_tasks_event_seq_status"
REDUNDANT = "idx_agent_tasks_event"


@pytest.fixture()
def conn(tmp_path, monkeypatch):
    c = sqlite3.connect(str(tmp_path / "mig3794.db"))
    c.executescript(
        """
        CREATE TABLE agent_tasks (
            id TEXT PRIMARY KEY,
            event_seq INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT ''
        );
        CREATE INDEX idx_agent_tasks_event ON agent_tasks(event_seq);
        """
    )
    c.commit()
    from src.kernel import session_manager
    monkeypatch.setattr(session_manager, "db", c)
    monkeypatch.setattr(db_setup, "_migration_conn", lambda domain, default=None: c)
    return c


def _index_names(conn) -> set:
    return {r[1] for r in conn.execute("PRAGMA index_list('agent_tasks')").fetchall()}


def test_migration_registered_for_runtime_domain():
    migs = [m for m in db_setup._MIGRATIONS if m.version == VERSION]
    assert len(migs) == 1, f"{VERSION} 必须且只能登记一次"
    m = migs[0]
    assert m.name == NAME
    assert m.kind == "safe", "纯补索引迁移，kind=safe（存量库启动即补）"
    assert tuple(m.domains) == ("runtime",), "agent_tasks 属 runtime 域，三库模式下必须由 runtime 进程执行"
    assert m.fn is db_setup._fn_add_agent_tasks_event_seq_status_index


def test_fn_creates_composite_index_and_reclaims_left_prefix(conn):
    db_setup._fn_add_agent_tasks_event_seq_status_index()
    names = _index_names(conn)
    assert COMPOSITE in names, "组合索引必须建成（1205 根因：NOT EXISTS 逐行扫热表）"
    assert REDUNDANT not in names, "组合索引已覆盖 event_seq 左前缀，旧单列索引应回收"


def test_fn_is_idempotent(conn):
    db_setup._fn_add_agent_tasks_event_seq_status_index()
    db_setup._fn_add_agent_tasks_event_seq_status_index()
    names = _index_names(conn)
    assert COMPOSITE in names
    assert REDUNDANT not in names


def test_mysql_ddl_uses_text_prefix_and_avoids_if_not_exists(monkeypatch):
    executed = []

    class _Cur:
        def execute(self, sql, params=None):
            executed.append(sql)

    class _Conn:
        def cursor(self):
            return _Cur()

        def commit(self):
            pass

        def rollback(self):
            pass

    fake = _Conn()
    monkeypatch.setattr(db_setup, "_migration_conn", lambda domain, default=None: fake)
    monkeypatch.setattr(db_setup, "_mysql_backend", lambda: True)
    monkeypatch.setattr(db_setup, "_index_present", lambda c, table, name: False)

    db_setup._fn_add_agent_tasks_event_seq_status_index()

    creates = [s for s in executed if "CREATE INDEX" in s]
    assert creates, "MySQL 路径必须下发 CREATE INDEX"
    assert "IF NOT EXISTS" not in creates[0], "MySQL 不支持 CREATE INDEX IF NOT EXISTS（1064）"
    assert "status(191)" in creates[0], "TEXT 列建索引必须带前缀长度（1170）"


def test_index_ddl_not_in_frozen_legacy_track():
    src = inspect.getsource(db_setup._create_indexes)
    assert COMPOSITE not in src, (
        "补索引必须走 register_migration：写进冻结老轨 _create_indexes() 时存量库永不执行，"
        "只在新库首跑/执行器异常兜底时才跑得到")
