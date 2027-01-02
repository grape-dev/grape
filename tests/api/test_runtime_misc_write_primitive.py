import contextlib
import sqlite3

import pytest

from src.domains.runtime import public as rt
from src.domains.mgmt import public as mgmt
from src.kernel import db_registry


class FakeCursor:
    def __init__(self, rowcount=1, lastrowid=42):
        self.rowcount = rowcount
        self.lastrowid = lastrowid
        self.executed = []

    def execute(self, sql, args=None):
        self.executed.append((" ".join(sql.split()), args))
        return self.rowcount

    def close(self):
        pass


def install(monkeypatch, cur):
    @contextlib.contextmanager
    def _ctx(domain):
        assert domain == "runtime"
        yield cur

    monkeypatch.setattr(db_registry, "cursor", _ctx)
    return cur


@pytest.fixture()
def runtime_db(monkeypatch):
    from src.kernel import session_manager as sm
    db = sqlite3.connect(':memory:')
    sm.db.backup(db)
    for table in ('event_action_filter', 'repo_im_group_binding'):
        db.execute(f"DELETE FROM {table}")
    db.commit()

    @contextlib.contextmanager
    def _cursor(write=False, hold_process_lock=True):
        c = db.cursor()
        yield c
        if write:
            db.commit()

    monkeypatch.setattr(rt, '_any_cursor', _cursor)
    monkeypatch.setattr(mgmt, '_any_cursor', _cursor)
    yield db
    db.close()


def test_mark_detach_rebound(monkeypatch):
    cur = install(monkeypatch, FakeCursor(rowcount=2))
    assert rt.mark_detach_rebound(31, "sre", "2026-11-13T23:00:00+00:00") == 2
    sql, args = cur.executed[0]
    assert sql == ("UPDATE scene_engine_detach_log SET rebound_at=%s "
                   "WHERE scene_row_id=%s AND node_tag=%s "
                   "AND (rebound_at='' OR rebound_at IS NULL)")
    assert args == ("2026-11-13T23:00:00+00:00", 31, "sre")


def test_delete_autopilot_executions(monkeypatch):
    cur = install(monkeypatch, FakeCursor(rowcount=3))
    assert rt.delete_autopilot_executions(7) == 3
    assert cur.executed[0] == ("DELETE FROM autopilot_executions WHERE task_id=%s", (7,))


def test_set_autopilot_findings(monkeypatch):
    cur = install(monkeypatch, FakeCursor(rowcount=1))
    assert rt.set_autopilot_findings(9, '{"a":1}') == 1
    assert cur.executed[0] == ("UPDATE autopilot_executions SET findings_json=%s WHERE id=%s",
                               ('{"a":1}', 9))


def test_set_repo_im_notifications_updates_every_binding(runtime_db):
    for i, (auto, notify) in enumerate(((1, 1), (0, 1), (1, 0))):
        runtime_db.execute(
            "INSERT INTO repo_im_group_binding (im_chat_id, repo_key, auto_impl_enabled, notify_enabled) "
            "VALUES (?,?,?,?)", (f"chat-{i}", f"org/repo-{i}", auto, notify))
    runtime_db.commit()
    assert rt.set_repo_im_notifications(0, 1) == 3
    rows = runtime_db.execute(
        "SELECT auto_impl_enabled, notify_enabled FROM repo_im_group_binding").fetchall()
    assert rows == [(0, 1), (0, 1), (0, 1)]


def test_add_event_action_filter_inserts_row(runtime_db):
    rid = rt.add_event_action_filter(
        {"event_type": "issue_opened", "action": "allow", "allow": 1, "actor": "any"},
        "2026-11-13T23:00:00+00:00")
    assert rid > 0
    row = runtime_db.execute(
        "SELECT event_type, action, allow, actor, created_at, updated_at "
        "FROM event_action_filter WHERE id=?", (rid,)).fetchone()
    assert row == ("issue_opened", "allow", 1, "any",
                   "2026-11-13T23:00:00+00:00", "2026-11-13T23:00:00+00:00")


def test_update_event_action_filter_whitelist(runtime_db):
    runtime_db.execute(
        "INSERT INTO event_action_filter (event_type, action, allow, priority, updated_at) "
        "VALUES ('issue_opened', 'allow', 1, 0, 'old')")
    runtime_db.commit()
    n = rt.update_event_action_filter(
        runtime_db.execute("SELECT id FROM event_action_filter").fetchone()[0],
        {"allow": 0, "priority": 10}, "T")
    assert n == 1
    assert runtime_db.execute(
        "SELECT allow, priority, updated_at FROM event_action_filter").fetchone() == (0, 10, "T")


def test_update_event_action_filter_rejects_unknown_column(monkeypatch):
    with pytest.raises(ValueError):
        rt.update_event_action_filter(5, {"event_type": "x"}, "T")


def test_update_event_action_filter_empty_is_noop(runtime_db):
    runtime_db.execute(
        "INSERT INTO event_action_filter (event_type, action, allow, updated_at) "
        "VALUES ('issue_opened', 'allow', 1, 'old')")
    runtime_db.commit()
    assert rt.update_event_action_filter(1, {}, "T") == 0
    assert runtime_db.execute(
        "SELECT updated_at FROM event_action_filter").fetchone() == ("old",)


def test_delete_event_action_filter(runtime_db):
    rid = runtime_db.execute(
        "INSERT INTO event_action_filter (event_type, action) VALUES ('mr_opened', 'block')").lastrowid
    runtime_db.commit()
    assert rt.delete_event_action_filter(rid) == 1
    assert runtime_db.execute("SELECT COUNT(*) FROM event_action_filter").fetchone()[0] == 0


def test_delete_event_action_filter_missing_returns_zero(runtime_db):
    assert rt.delete_event_action_filter(999) == 0
