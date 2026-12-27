"""Issue #4890 迁移 202612270001 行为锁：幽灵 firing 存量事件收口。

口径（AC5 行为级测试，此前仅靠 post_check 自证）：
- 创建：id IN (1009,1933,3350) 且 status='firing' 的存量事件被置 resolved；
- 精确匹配：非目标 id 的 firing 事件不受波及；
- 幂等：二次执行不报错、已 resolved 的事件 resolved_at 不被二次改写；
- post_check：仍有目标事件 firing 时必须抛出（迁移执行器据此不盖章、下次重试），
  收敛后通过；缺表库（非 insight 域）fn/post_check 双跳过。
"""
import contextlib
import sqlite3

import pytest

from src.api import db_setup

_TARGET_IDS = (1009, 1933, 3350)


@pytest.fixture
def conn(tmp_path, monkeypatch):
    c = sqlite3.connect(str(tmp_path / "issue_4890_migration.db"))
    c.execute(
        "CREATE TABLE obs_alert_events ("
        "id INTEGER PRIMARY KEY, rule_id INTEGER, status TEXT,"
        " first_fired_at TEXT, resolved_at TEXT, last_seen_at TEXT, updated_at TEXT)")
    for _id in _TARGET_IDS:
        if _id == 1009:
            continue
        c.execute(
            "INSERT INTO obs_alert_events (id, rule_id, status, first_fired_at, resolved_at,"
            " last_seen_at, updated_at)"
            " VALUES (?,?, 'firing', '2026-11-01T00:00:00', NULL,"
            " '2026-11-02T00:00:00', '2026-11-02T00:00:00')", (_id, 7))
    c.execute(
        "INSERT INTO obs_alert_events (id, rule_id, status, first_fired_at, resolved_at,"
        " last_seen_at, updated_at)"
        " VALUES (9999, 7, 'firing', '2026-11-01T00:00:00', NULL,"
        " '2026-11-02T00:00:00', '2026-11-02T00:00:00')")
    c.execute(
        "INSERT INTO obs_alert_events (id, rule_id, status, first_fired_at, resolved_at,"
        " last_seen_at, updated_at)"
        " VALUES (1009, 7, 'resolved', '2026-10-01T00:00:00', '2026-10-05T00:00:00',"
        " '2026-10-01T00:00:00', '2026-10-05T00:00:00')")
    c.commit()
    monkeypatch.setattr(db_setup, "db", c)
    monkeypatch.setattr(db_setup, "db_lock", contextlib.nullcontext())
    yield c
    c.close()


def _status_map(conn):
    return {r[0]: (r[1], r[2], r[3]) for r in conn.execute(
        "SELECT id, status, first_fired_at, resolved_at FROM obs_alert_events").fetchall()}


def test_migration_resolves_target_firing_events(conn):
    db_setup._fn_resolve_ghost_firing_events_issue4890()
    after = _status_map(conn)
    for _id in (1933, 3350):
        assert after[_id][0] == "resolved"
        assert after[_id][1] == "2026-11-01T00:00:00"
        assert after[_id][2]
        row = conn.execute(
            "SELECT last_seen_at, updated_at FROM obs_alert_events WHERE id=?", (_id,)
        ).fetchone()
        assert row == ("2026-11-02T00:00:00", "2026-11-02T00:00:00")
    assert after[9999][0] == "firing"
    assert after[1009][2] == "2026-10-05T00:00:00"


def test_migration_is_idempotent(conn):
    db_setup._fn_resolve_ghost_firing_events_issue4890()
    snap = _status_map(conn)
    db_setup._fn_resolve_ghost_firing_events_issue4890()
    assert _status_map(conn) == snap


def test_postcheck_passes_after_migration(conn):
    db_setup._fn_resolve_ghost_firing_events_issue4890()
    db_setup._postcheck_resolve_ghost_firing_events_issue4890()


def test_postcheck_guard_blocks_stamping_when_target_still_firing(conn):
    """目标事件仍 firing → post_check 抛出（不盖章，下次启动重试）。"""
    conn.execute("UPDATE obs_alert_events SET status='firing' WHERE id=1933")
    conn.commit()
    with pytest.raises(RuntimeError):
        db_setup._postcheck_resolve_ghost_firing_events_issue4890()


def test_migration_skips_library_without_table(tmp_path, monkeypatch):
    c = sqlite3.connect(str(tmp_path / "issue_4890_empty.db"))
    monkeypatch.setattr(db_setup, "db", c)
    monkeypatch.setattr(db_setup, "db_lock", contextlib.nullcontext())
    try:
        db_setup._fn_resolve_ghost_firing_events_issue4890()
        db_setup._postcheck_resolve_ghost_firing_events_issue4890()
    finally:
        c.close()


def test_count_firing_alert_events_missing_table_returns_zero(tmp_path, monkeypatch):
    import contextlib

    from src.domains.insight.observability import alerts as al
    from src.kernel import owner_db

    c = sqlite3.connect(str(tmp_path / "issue_4890_no_obs.db"))
    monkeypatch.setattr(owner_db, "db_pair", lambda domain: (c, contextlib.nullcontext()))
    try:
        assert al.count_firing_alert_events(_TARGET_IDS) == 0
    finally:
        c.close()


def test_migration_registered_with_literal_track_fields():
    """AGENTS.md §7：字面量 register_migration 登记、insight 域、safe 档。"""
    m = next(m for m in db_setup._MIGRATIONS if m.version == "202612270001")
    assert m.name == "issue4890-resolve-ghost-firing-events"
    assert m.kind == "safe"
    assert m.domains == ("insight",)
    assert callable(m.fn) and callable(m.post_check)
