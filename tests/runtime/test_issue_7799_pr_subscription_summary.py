"""Issue #7799: PR subscription summary materialization invariants.

Covers: dirty-queue rebuild (raw SQL inserts/updates caught by SQLite triggers),
one summary row per PR independent of event volume, recent/failure aggregates,
and disposal-driven card status refresh.
"""
import json
import sqlite3

import pytest

from src.domains.runtime import pr_subscription_summary as S

RK = "gitcode:test/i7799"
PR = 7799
SCENE = "scene-7799"

_EVENTS_DDL = """
CREATE TABLE events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    repo_key TEXT NOT NULL,
    event_type TEXT NOT NULL,
    issue_id TEXT DEFAULT '',
    title TEXT DEFAULT '',
    summary TEXT DEFAULT '',
    actor TEXT DEFAULT '',
    agent_type TEXT DEFAULT '',
    status TEXT DEFAULT 'pending',
    created_at TEXT DEFAULT '',
    result TEXT DEFAULT '',
    scene_id TEXT DEFAULT '',
    exit_code INTEGER DEFAULT NULL,
    started_at TEXT DEFAULT '',
    completed_at TEXT DEFAULT '',
    failure_info TEXT DEFAULT '',
    payload MEDIUMTEXT DEFAULT '{}'
)
"""

_DISP_DDL = """
CREATE TABLE grape_t_pr_failure_disposition (
    id TEXT PRIMARY KEY,
    repo_key TEXT,
    pr_number INTEGER,
    event_seq INTEGER,
    scene_id TEXT DEFAULT '',
    action TEXT DEFAULT '',
    reason TEXT DEFAULT '',
    evidence TEXT DEFAULT '',
    actor TEXT DEFAULT '',
    created_at TEXT DEFAULT ''
)
"""


@pytest.fixture()
def conn():
    c = sqlite3.connect(":memory:", check_same_thread=False)
    c.execute(_EVENTS_DDL)
    c.execute(_DISP_DDL)
    c.commit()
    S.ensure_schema(c.cursor())
    c.commit()
    yield c
    c.close()


def _insert(conn, status="completed", result="", payload=None, type_="a2a_event"):
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO events (repo_key, issue_id, event_type, agent_type, title, status, "
        "result, scene_id, payload) VALUES (?,?,?,?,?,?,?,?,?)",
        (RK, f"#pr_{PR}_{SCENE}", type_, "qa", f"title-{status}", status,
         result, SCENE, json.dumps(payload or {})))
    conn.commit()
    return cur.lastrowid


def test_one_summary_row_independent_of_event_volume(conn):
    for i in range(50):
        _insert(conn, "completed", f"ok-{i}")
    cur = conn.cursor()
    S.flush_pr_subscription_summary(cur, [RK])
    conn.commit()
    rows = S.fetch_full_rows(cur, [RK])
    assert len(rows) == 1
    assert int(rows[0][7]) == 50
    meta = json.loads(rows[0][8])
    assert len(meta["recent"]) == 50
    assert meta["latest"]["status"] == "completed"

    # Doubling event volume keeps the summary row count at one (O(PR), not O(events)).
    for i in range(50):
        _insert(conn, "completed", f"extra-{i}")
    S.flush_pr_subscription_summary(cur, [RK])
    conn.commit()
    rows2 = S.fetch_full_rows(cur, [RK])
    assert len(rows2) == 1
    assert int(rows2[0][7]) == 100
    meta2 = json.loads(rows2[0][8])
    assert len(meta2["recent"]) == 50


def test_update_status_and_disposition_refresh_card(conn):
    fail_seq = _insert(conn, "failed", "boom", payload={"head_sha": "abc1234"})
    cur = conn.cursor()
    S.flush_pr_subscription_summary(cur, [RK])
    conn.commit()
    row = S.fetch_full_rows(cur, [RK])[0]
    assert row[5] == "failed"
    meta = json.loads(row[8])
    assert meta["latest"]["_ver"]["target_version"] == "abc1234"

    conn.execute(
        "INSERT INTO grape_t_pr_failure_disposition (id, repo_key, pr_number, event_seq) "
        "VALUES (?,?,?,?)", ("d1", RK, PR, fail_seq))
    conn.commit()
    S.mark_pr_subscription_dirty(cur, RK, f"#pr_{PR}")
    S.flush_pr_subscription_summary(cur, [RK])
    conn.commit()
    row = S.fetch_full_rows(cur, [RK])[0]
    assert row[5] == "disposed"


def test_deleted_pr_event_removes_summary(conn):
    _insert(conn, "completed", "ok")
    cur = conn.cursor()
    S.flush_pr_subscription_summary(cur, [RK])
    conn.commit()
    assert len(S.fetch_full_rows(cur, [RK])) == 1
    conn.execute("DELETE FROM events WHERE repo_key=?", (RK,))
    conn.commit()
    S.flush_pr_subscription_summary(cur, [RK])
    conn.commit()
    assert S.fetch_full_rows(cur, [RK]) == []
