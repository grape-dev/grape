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


def _flush_summary(c, repo_keys, pr_number=0):
    scopes = S._scopes_of(repo_keys)
    aliases = S._aliases_by_scope(repo_keys)
    S.ensure_schema(c)
    changed = []
    for scope in scopes:
        alias_keys = aliases.get(scope)
        scope_sql, params = S._scope_predicate(scope, aliases=alias_keys)
        c.execute(
            f"SELECT repo_key, issue_id FROM {S.DIRTY_TABLE} WHERE {scope_sql}", params)
        rows = c.fetchall() or []
        targets = set()
        for raw_rk, iid in rows:
            n = S.parse_pr_number_from_issue_id(iid)
            if n > 0 and (not pr_number or n == int(pr_number)):
                targets.add(n)
        c.execute(f"SELECT initialized FROM {S.STATE_TABLE} WHERE repo_key=?", (scope,))
        st = c.fetchone()
        initialized = bool(st and int(st[0] or 0))
        did_change = False
        if not initialized:
            S.backfill_repo_summaries(c, scope, aliases=alias_keys)
            did_change = True
            c.execute(f"DELETE FROM {S.DIRTY_TABLE} WHERE {scope_sql}", params)
            targets = set()
        for n in sorted(targets):
            S.rebuild_pr_summary(c, scope, n, aliases=alias_keys)
            did_change = True
        if did_change:
            if targets:
                for raw_rk, iid in rows:
                    if S.parse_pr_number_from_issue_id(iid) in targets:
                        c.execute(
                            f"DELETE FROM {S.DIRTY_TABLE} WHERE repo_key=? AND issue_id=?",
                            (raw_rk, iid))
            c.execute(
                f"UPDATE {S.STATE_TABLE} SET generation=generation+1 WHERE repo_key=?",
                (scope,))
            changed.append(scope)
    return changed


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
    _flush_summary(cur, [RK])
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
    _flush_summary(cur, [RK])
    conn.commit()
    rows2 = S.fetch_full_rows(cur, [RK])
    assert len(rows2) == 1
    assert int(rows2[0][7]) == 100
    meta2 = json.loads(rows2[0][8])
    assert len(meta2["recent"]) == 50


def test_update_status_and_disposition_refresh_card(conn):
    fail_seq = _insert(conn, "failed", "boom", payload={"head_sha": "abc1234"})
    cur = conn.cursor()
    _flush_summary(cur, [RK])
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
    _flush_summary(cur, [RK])
    conn.commit()
    row = S.fetch_full_rows(cur, [RK])[0]
    assert row[5] == "disposed"


def test_deleted_pr_event_removes_summary(conn):
    _insert(conn, "completed", "ok")
    cur = conn.cursor()
    _flush_summary(cur, [RK])
    conn.commit()
    assert len(S.fetch_full_rows(cur, [RK])) == 1
    conn.execute("DELETE FROM events WHERE repo_key=?", (RK,))
    conn.commit()
    _flush_summary(cur, [RK])
    conn.commit()
    assert S.fetch_full_rows(cur, [RK]) == []


RK_ALIAS = "github:test/i7799"


def _insert_under(conn, repo_key, pr, status="completed", result="", payload=None,
                  type_="a2a_event", title=None):
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO events (repo_key, issue_id, event_type, agent_type, title, status, "
        "result, scene_id, payload) VALUES (?,?,?,?,?,?,?,?,?)",
        (repo_key, f"#pr_{pr}_{SCENE}", type_, "qa", title or f"title-{status}", status,
         result, SCENE, json.dumps(payload or {})))
    conn.commit()
    return cur.lastrowid


def test_scope_batches_are_bounded_and_resumable(conn):
    cur = conn.cursor()
    for pr in range(1, 8):
        cur.execute(
            "INSERT INTO events (repo_key, issue_id, event_type, agent_type, title, "
            "status, result, scene_id, payload) VALUES (?,?,?,?,?,?,?,?,?)",
            (RK, f"#pr_{pr}_s", "a2a_event", "qa", f"title-{pr}", "completed",
             "", SCENE, "{}"))
    conn.commit()
    scope = S.repo_scope(RK)
    out1 = S.initialize_scope_batch(cur, scope, max_prs=3)
    conn.commit()
    assert out1["done"] is False
    cur.execute(f"SELECT COUNT(*) FROM {S.CARD_TABLE}")
    assert cur.fetchone()[0] == 3
    out2 = S.initialize_scope_batch(cur, scope, max_prs=3)
    conn.commit()
    assert out2["done"] is False
    cur.execute(f"SELECT COUNT(*) FROM {S.CARD_TABLE}")
    assert cur.fetchone()[0] == 6
    out3 = S.initialize_scope_batch(cur, scope, max_prs=3)
    conn.commit()
    assert out3["done"] is True
    cur.execute(f"SELECT COUNT(*) FROM {S.CARD_TABLE}")
    assert cur.fetchone()[0] == 7
    cur.execute(f"SELECT initialized FROM {S.STATE_TABLE} WHERE repo_key=?", (scope,))
    assert cur.fetchone()[0] == 1
    for _ in range(10):
        flushed = S.flush_dirty_scope_batch(cur, scope, max_prs=2)
        conn.commit()
        if flushed["done"] and not flushed["changed"]:
            break
    cur.execute(f"SELECT COUNT(*) FROM {S.DIRTY_TABLE}")
    assert cur.fetchone()[0] == 0
    cur.execute(f"SELECT COUNT(*) FROM {S.CARD_TABLE}")
    assert cur.fetchone()[0] == 7



def test_initialization_scans_missing_scope_only_once(conn, monkeypatch):
    cur = conn.cursor()
    rk = "gitcode:test/init-once"
    for pr in range(1, 4):
        cur.execute(
            "INSERT INTO events (repo_key, issue_id, event_type, agent_type, title, "
            "status, result, scene_id, payload) VALUES (?,?,?,?,?,?,?,?,?)",
            (rk, f"#pr_{pr}_s", "a2a_event", "qa", f"title-{pr}", "completed",
             "", SCENE, "{}"))
    conn.commit()
    scope = S.repo_scope(rk)
    S._INIT_QUEUES.pop(scope, None)
    calls = []
    orig = S._missing_card_pr_numbers

    def _scan(c, sc, aliases):
        calls.append(sc)
        return orig(c, sc, aliases)

    monkeypatch.setattr(S, "_missing_card_pr_numbers", _scan)
    for _ in range(3):
        out = S.initialize_scope_batch(cur, scope, max_prs=1)
        conn.commit()
    assert out["done"] is True
    assert calls == [scope]
    cur.execute(f"SELECT COUNT(*) FROM {S.CARD_TABLE} WHERE repo_key=?", (scope,))
    assert cur.fetchone()[0] == 3

def test_maintenance_drain_batch_initializes_then_drains_dirty(conn, monkeypatch):
    import threading
    import src.kernel.owner_db as owner_db

    cur = conn.cursor()
    for pr in range(1, 4):
        cur.execute(
            "INSERT INTO events (repo_key, issue_id, event_type, agent_type, title, "
            "status, result, scene_id, payload) VALUES (?,?,?,?,?,?,?,?,?)",
            (RK, f"#pr_{pr}_s", "a2a_event", "qa", f"title-{pr}", "completed",
             "", SCENE, "{}"))
    conn.commit()

    class _Proxy:
        def cursor(self):
            return conn.cursor()

        def commit(self):
            conn.commit()

        def rollback(self):
            conn.rollback()

    monkeypatch.setattr(owner_db, "db_pair",
                        lambda name: (_Proxy(), threading.RLock()))
    monkeypatch.setattr(S, "_MAINT_BATCH_PR_LIMIT", 1)
    monkeypatch.setattr(S, "_MAINT_PENDING", [])
    monkeypatch.setattr(S, "_MAINT_PENDING_SET", set())
    for _ in range(3):
        assert S.drain_pr_summary_maintenance_once() is True
    cur.execute(f"SELECT COUNT(*) FROM {S.CARD_TABLE}")
    assert cur.fetchone()[0] == 3
    cur.execute(f"SELECT initialized FROM {S.STATE_TABLE} WHERE repo_key=?",
                (S.repo_scope(RK),))
    assert cur.fetchone()[0] == 1
    for _ in range(5):
        S.drain_pr_summary_maintenance_once()
    cur.execute(f"SELECT COUNT(*) FROM {S.DIRTY_TABLE}")
    assert cur.fetchone()[0] == 0


def test_maintenance_loop_keeps_lease_across_batches(monkeypatch):
    import threading
    stop = threading.Event()
    counts = {"acq": 0, "ren": 0, "rel": 0, "drain": 0}

    def _drain():
        counts["drain"] += 1
        if counts["drain"] >= 3:
            stop.set()
        return True

    monkeypatch.setattr(S, "_maintenance_lease_acquire",
                        lambda: (counts.__setitem__("acq", counts["acq"] + 1) or True))
    monkeypatch.setattr(S, "_maintenance_lease_renew",
                        lambda: (counts.__setitem__("ren", counts["ren"] + 1) or True))
    monkeypatch.setattr(S, "_maintenance_lease_release",
                        lambda: counts.__setitem__("rel", counts["rel"] + 1))
    monkeypatch.setattr(S, "drain_pr_summary_maintenance_once", _drain)
    monkeypatch.setattr(S, "_notify_cache_invalidators", lambda: None)
    S._maint_pause = 0
    S._maintenance_loop(stop)
    assert counts["drain"] == 3
    assert counts["acq"] == 1, "must not re-acquire the lease while already holding it"
    assert counts["ren"] == 3
    assert counts["rel"] == 1


def test_migration_ensure_backfills_and_raises_on_failure(conn, monkeypatch):
    conn.execute("DELETE FROM events")
    conn.execute("DELETE FROM grape_t_pr_subscription_card")
    conn.execute("DELETE FROM grape_t_pr_subscription_state")
    conn.execute("DELETE FROM grape_t_pr_subscription_dirty")
    conn.commit()
    _insert_under(conn, RK, PR, "failed", payload={"head_sha": "abcdef1"})
    S.migration_ensure(conn)
    rows = S.fetch_full_rows(conn.cursor(), [RK])
    assert len(rows) == 1
    c = conn.cursor()
    c.execute("SELECT initialized FROM grape_t_pr_subscription_state WHERE repo_key=?", ("test/i7799",))
    assert int(c.fetchone()[0]) == 1

    conn.execute("DELETE FROM grape_t_pr_subscription_card")
    conn.execute("DELETE FROM grape_t_pr_subscription_state")
    conn.commit()
    _insert_under(conn, RK, 7810, "failed")
    monkeypatch.setattr(S, "rebuild_pr_summary",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("backfill boom")))
    with pytest.raises(RuntimeError):
        S.migration_ensure(conn)
    c.execute("SELECT initialized FROM grape_t_pr_subscription_state WHERE repo_key=?", ("test/i7799",))
    row = c.fetchone()
    assert row is None or int(row[0] or 0) == 0


def test_flush_backfills_existing_schema_when_state_uninitialized(conn):
    # Schema/tables already exist (fixture created them), but no state row: the
    # dirty event must still trigger a full backfill instead of being skipped.
    _insert_under(conn, RK, 7820, "completed")
    c = conn.cursor()
    conn.execute("DELETE FROM grape_t_pr_subscription_state WHERE repo_key=?", ("test/i7799",))
    conn.commit()
    _flush_summary(c, [RK])
    conn.commit()
    rows = S.fetch_full_rows(c, [RK])
    assert [int(r[1]) for r in rows] == [7820]


def test_multi_key_alias_merges_history_and_disposition(conn):
    fail_seq = _insert_under(conn, RK, PR, "failed", payload={"head_sha": "abc1234"})
    _insert_under(conn, RK_ALIAS, PR, "failed", payload={"head_sha": "abc1234"})
    cur = conn.cursor()
    # Disposition lands on the other candidate key; rebuild must still see it.
    conn.execute(
        "INSERT INTO grape_t_pr_failure_disposition (id, repo_key, pr_number, event_seq) "
        "VALUES (?,?,?,?)", ("d-alias-1", RK_ALIAS, PR, fail_seq))
    conn.commit()
    S.mark_pr_subscription_dirty(cur, RK_ALIAS, f"#pr_{PR}")
    _flush_summary(cur, [RK, RK_ALIAS])
    conn.commit()
    rows = S.fetch_full_rows(cur, [RK])
    assert len(rows) == 1, "same logical repo aliases must collapse to one card"
    assert int(rows[0][7]) == 2
    meta = json.loads(rows[0][8])
    assert meta["latest"]["_ver"]["target_version"] == "abc1234"


def test_q_matches_literal_substring_not_like_wildcards(conn):
    _insert_under(conn, RK, 7831, "completed", title="abc_def")
    _insert_under(conn, RK, 7832, "completed", title="abcXdef")
    _insert_under(conn, RK, 7833, "completed", title="100%_done")
    _insert_under(conn, RK, 7834, "completed", title="100x_done")
    cur = conn.cursor()
    _flush_summary(cur, [RK])
    conn.commit()
    assert S.count_light_rows(cur, [RK], q="abc_def") == 1
    assert [int(r[1]) for r in S.fetch_light_rows(cur, [RK], q="abc_def")] == [7831]
    assert S.count_light_rows(cur, [RK], q="100%_done") == 1
    assert [int(r[1]) for r in S.fetch_light_rows(cur, [RK], q="100%_done")] == [7833]


def test_mysql_ddl_installs_triggers_and_has_no_on_conflict():
    sqls = []

    class _FakeCursor:
        rowcount = 0
        def execute(self, sql, params=None):
            sqls.append((sql, params))
            return self
        def fetchone(self):
            return None
        def fetchall(self):
            return []

    import src.kernel.mysql_compat as mc
    orig_backend = mc.get_db_backend
    mc.get_db_backend = lambda: "mysql"
    try:
        S.ensure_schema(_FakeCursor(), always_ensure=True)
    finally:
        mc.get_db_backend = orig_backend
    text = "\n".join(s for s, _ in sqls)
    assert "CREATE TRIGGER trg_pr_sub_card_events_ins" in text
    assert "CREATE TRIGGER trg_pr_sub_card_events_upd" in text
    assert "CREATE TRIGGER trg_pr_sub_card_events_del" in text
    assert "INSERT IGNORE INTO grape_t_pr_subscription_dirty" in text

    class _BadCursor(_FakeCursor):
        def execute(self, sql, params=None):
            sqls.append((sql, params))
            if "CREATE TRIGGER" in sql:
                raise RuntimeError("trigger permission denied")
            return self

    mc.get_db_backend = lambda: "mysql"
    try:
        with pytest.raises(RuntimeError):
            S.ensure_schema(_BadCursor(), always_ensure=True)
    finally:
        mc.get_db_backend = orig_backend


def test_migration_verify_requires_triggers(conn):
    S.migration_verify(conn)
    conn.execute("DROP TRIGGER trg_pr_sub_card_events_ins")
    conn.commit()
    with pytest.raises(RuntimeError):
        S.migration_verify(conn)


def test_sqlite_ddl_avoids_on_conflict_and_installs_triggers():
    sqls = []

    class _FakeCursor:
        rowcount = 0
        def execute(self, sql, params=None):
            sqls.append((sql, params))
            return self
        def fetchone(self):
            return None
        def fetchall(self):
            return []

    import src.kernel.mysql_compat as mc
    orig_backend = mc.get_db_backend
    mc.get_db_backend = lambda: "sqlite"
    try:
        S.ensure_schema(_FakeCursor(), always_ensure=True)
    finally:
        mc.get_db_backend = orig_backend
    text = "\n".join(s for s, _ in sqls)
    assert "INSERT OR IGNORE INTO grape_t_pr_subscription_dirty" in text
    assert "ON CONFLICT" not in text.upper()
    assert "CREATE TRIGGER" in text
    assert "trg_pr_sub_card_events_ins" in text


def test_pr_summary_alerts_have_bucket_and_threshold_rule():
    from pathlib import Path
    import yaml
    path = Path(__file__).resolve().parents[2].joinpath("deploy/alerts.yml")
    with open(path, encoding="utf-8") as fh:
        doc = yaml.safe_load(fh) or {}
    rules = {}
    for group in doc.get("groups") or []:
        for rule in group.get("rules") or []:
            if rule.get("alert"):
                rules[rule["alert"]] = rule
    rule = rules.get("GrapeIssueListPrSummaryRowsHigh")
    assert rule is not None
    expr = str(rule.get("expr") or "")
    assert "grape_runtime_issues_pr_summary_rows_bucket" in expr
    assert "> 500" in expr
