"""Issue #7799: route-level summary list paging, filters, versions and guards.

Covers the list route contract end to end against a real SQLite schema:
page-merged ordering vs legacy scan, q/statuses filtering, version diagnosis
equivalence, read-your-writes via dirty triggers, fallback on summary failure,
single-flight dedupe for concurrent page windows, and no full event payload scan.
"""
import contextlib
import json
import sqlite3
import threading

import pytest

import src.domains.runtime.event_status as es
import src.domains.runtime.issues_center as issues_center
import src.domains.runtime.routes.issues as ri
from src.domains.runtime import pr_subscription_summary as S
from src.domains.runtime.engine import cascade as cascade_mod
import src.kernel.session_manager as sm

RK = "gitcode:org/i7799"
RK_ALIAS = "github:org/i7799"
REPO_KEYS = [RK, RK_ALIAS]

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
    payload MEDIUMTEXT DEFAULT '{}',
    entity_type TEXT DEFAULT '',
    runtime TEXT DEFAULT '',
    skill TEXT DEFAULT ''
)
"""

_OTHER_DDL = (
    """
    CREATE TABLE grape_t_pr_failure_disposition (
        id TEXT PRIMARY KEY, repo_key TEXT, pr_number INTEGER, event_seq INTEGER,
        scene_id TEXT DEFAULT '', action TEXT DEFAULT '', reason TEXT DEFAULT '',
        evidence TEXT DEFAULT '', actor TEXT DEFAULT '', created_at TEXT DEFAULT ''
    )
    """,
    """
    CREATE TABLE grape_t_pr_intervention_ticket (
        id TEXT PRIMARY KEY, repo_key TEXT, pr_number INTEGER, event_seq INTEGER,
        issue_number TEXT DEFAULT '', action TEXT DEFAULT '', created_at TEXT DEFAULT ''
    )
    """,
    """
    CREATE TABLE issue (
        id INTEGER PRIMARY KEY, repo_key TEXT, issue_number TEXT, status TEXT,
        review_refs TEXT DEFAULT '', stage TEXT DEFAULT ''
    )
    """,
)


class _Proxy:
    def __init__(self, conn):
        self.conn = conn

    def cursor(self):
        return self.conn.cursor()

    def commit(self):
        self.conn.commit()

    def rollback(self):
        self.conn.rollback()


@pytest.fixture()
def route_env(monkeypatch):
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.execute(_EVENTS_DDL)
    for ddl in _OTHER_DDL:
        conn.execute(ddl)
    conn.commit()
    S.ensure_schema(conn.cursor())
    conn.commit()
    state = {
        "issues": [],
        "events_sql": [],
        "summary_mode": "summary",
    }

    def _fake_count(where, params, label=""):
        return len(state["issues"])

    def _fake_query(where, params, order_by, include_user_id=False, limit=None, offset=None):
        rows = sorted(
            [dict(r) for r in state["issues"]],
            key=lambda it: str(it.get("created_at") or ""),
            reverse=("DESC" in str(order_by)),
        )
        off = int(offset or 0)
        if limit is None:
            return rows[off:]
        return rows[off:off + int(limit)]

    @contextlib.contextmanager
    def _fake_read(_proxy):
        c = conn.cursor()
        try:
            yield c
        finally:
            c.close()

    monkeypatch.setattr(sm, "db_lock", threading.RLock())
    monkeypatch.setattr(sm, "db", conn)
    monkeypatch.setattr(ri, "_rt_db", _Proxy(conn))
    monkeypatch.setattr(ri, "runtime_read", _fake_read)
    monkeypatch.setattr(ri, "_repo_keys_of", lambda owner, repo: list(REPO_KEYS))
    monkeypatch.setattr(ri, "guard_repo_read", lambda *a, **k: None)
    monkeypatch.setattr(ri, "_group_events_by_issue", lambda ks, numbers=None: {})
    monkeypatch.setattr(ri, "_issue_stage_map", lambda ks, numbers=None: {})
    monkeypatch.setattr(ri, "_issue_attachments_batch", lambda ks, numbers=None: {})
    monkeypatch.setattr(ri, "_repo_scene_options", lambda owner, repo, q="": [])
    monkeypatch.setattr(ri, "_count_issues", _fake_count)
    monkeypatch.setattr(issues_center, "_query_tasks", _fake_query)
    monkeypatch.setattr(es, "latest_task_status_map", lambda c, seqs: {})
    monkeypatch.setattr(issues_center, "_nicknames_by_usernames", lambda actors: {})
    monkeypatch.setattr(cascade_mod, "fetch_display_meta", lambda c, seqs, results: {})

    orig_query = ri._query_pr_subscription_events
    orig_via = ri._query_pr_subscription_events_via_summary

    def _legacy_scan(repo_keys, scene_filter="", event_seq=0, pr_number=0, cache=False,
                     light=False, pr_numbers=None):
        if pr_numbers is not None:
            return orig_query(repo_keys, scene_filter=scene_filter, event_seq=event_seq,
                              cache=cache, light=light, pr_numbers=pr_numbers)
        return orig_query(repo_keys, scene_filter=scene_filter, event_seq=event_seq,
                          pr_number=pr_number, cache=cache, light=light)

    ri._pr_sub_cache_clear()
    conn.set_trace_callback(lambda stmt: state["events_sql"].append(str(stmt)))

    def _insert_event(pr, status="completed", title=None, payload=None,
                      created_at="2026-12-20T10:00:00+08:00", repo_key=RK):
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO events (repo_key, issue_id, event_type, agent_type, title, "
            "status, result, scene_id, payload, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (repo_key, f"#pr_{pr}", "a2a_event", "qa", title or f"pr-{pr}",
             status, "", "", json.dumps(payload or {}), created_at))
        conn.commit()
        return cur.lastrowid

    def _seed_issues(n):
        state["issues"] = [
            {"id": 1000 + i, "issue_number": str(6000 + i), "number": 6000 + i,
             "title": f"issue-{i}", "status": "completed", "is_pr_event": False,
             "created_at": f"2026-12-01T10:{i:02d}:00+08:00", "repo_key": RK}
            for i in range(n)
        ]

    def _call_route(legacy=False, monkeypatch=None, **kwargs):
        params = dict(status="", sort_order="desc", mode="time", assignees="",
                      creators="", q="", statuses="", scene_id="", page=1, per_page=10,
                      recent_terminal=0, include_deleted=0, include_synthetic=1,
                      user={"id": 1, "org_id": 0})
        params.update(kwargs)
        if not legacy:
            ri._pr_sub_cache_clear()
            return ri.list_repo_issues("org", "i7799", **params)
        mp = monkeypatch or pytest.MonkeyPatch()
        try:
            mp.setattr(ri, "_PR_SUMMARY_WINDOW_ENABLED", False)
            mp.setattr(ri, "_query_pr_subscription_events_via_summary",
                       lambda *a, **k: (None, False))
            mp.setattr(ri, "_query_pr_subscription_events", _legacy_scan)
            ri._pr_sub_cache_clear()
            return ri.list_repo_issues("org", "i7799", **params)
        finally:
            if monkeypatch is None:
                mp.undo()

    env = {
        "conn": conn, "state": state, "insert_event": _insert_event,
        "seed_issues": _seed_issues, "call_route": _call_route,
        "orig_query": orig_query, "orig_via": orig_via, "monkeypatch": monkeypatch,
    }
    yield env
    conn.set_trace_callback(None)
    conn.close()


def test_page_merge_order_matches_legacy_and_never_overshoots_page(route_env):
    route_env["seed_issues"](30)
    for i in range(1, 101):
        route_env["insert_event"](i, created_at=f"2026-12-20T10:{i:03d}:00+08:00")
    c = route_env["conn"].cursor()
    _flush_summary(c, REPO_KEYS)
    route_env["conn"].commit()
    out = route_env["call_route"](page=6, per_page=10, mode="time", sort_order="desc")
    assert len(out["issues"]) == 10, "merged page must never exceed per_page"
    nums = [it["issue_number"] for it in out["issues"]]
    assert nums == list(range(50, 40, -1))
    assert len(set(nums)) == len(nums)
    assert out["total"] == 130
    assert out["has_more"] is True

    legacy = route_env["call_route"](legacy=True, page=6, per_page=10,
                                     mode="time", sort_order="desc")
    assert [it["issue_number"] for it in legacy["issues"]] == nums
    assert legacy["total"] == out["total"]
    assert legacy["has_more"] == out["has_more"]


def test_q_literal_semantics_and_status_filter_match_legacy(route_env):
    route_env["insert_event"](701, title="abc_def")
    route_env["insert_event"](702, title="abcXdef")
    c = route_env["conn"].cursor()
    _flush_summary(c, REPO_KEYS)
    route_env["conn"].commit()
    out = route_env["call_route"](q="abc_def", page=1, per_page=10)
    assert [it["issue_number"] for it in out["issues"]] == [701]
    import src.domains.runtime.routes.issues as ri
    _orig_count = ri._count_issues
    _count_calls = []
    def _boom_count(*a, **k):
        _count_calls.append(1)
        raise AssertionError("q path must not run full issue COUNT")
    try:
        ri._count_issues = _boom_count
        _q2 = route_env["call_route"](q="abc_def", page=1, per_page=10)
        assert [it["issue_number"] for it in _q2["issues"]] == [701]
        assert _q2["total"] is None
        assert _q2["has_more"] == out["has_more"] is False
    finally:
        ri._count_issues = _orig_count
    legacy = route_env["call_route"](legacy=True, q="abc_def", page=1, per_page=10)
    assert [it["issue_number"] for it in legacy["issues"]] == [701]
    assert out["has_more"] == legacy["has_more"] is False

    route_env["insert_event"](703, status="failed", title="needs-fix")
    _flush_summary(c, REPO_KEYS)
    route_env["conn"].commit()
    out2 = route_env["call_route"](statuses="failed", page=1, per_page=10)
    assert [it["issue_number"] for it in out2["issues"]] == [703]
    assert out2["total"] == 1


def test_version_diagnosis_fields_match_legacy(route_env):
    route_env["insert_event"](801, status="failed", payload={"head_sha": "aaaa111"})
    route_env["insert_event"](801, status="completed", payload={"head_sha": "bbbb222"})
    c = route_env["conn"].cursor()
    _flush_summary(c, REPO_KEYS)
    route_env["conn"].commit()
    out = route_env["call_route"](q="pr-801", page=1, per_page=10)
    legacy = route_env["call_route"](legacy=True, q="pr-801", page=1, per_page=10)
    card = next(it for it in out["issues"] if it.get("is_pr_event"))
    lcard = next(it for it in legacy["issues"] if it.get("is_pr_event"))
    assert card["diagnosis"]["facts"]["failed_version"] == "aaaa111"
    assert card["diagnosis"]["facts"]["current_version"] == "bbbb222"
    assert card["diagnosis"]["facts"]["version_changed"] is True
    for key in ("failed_version", "current_version", "version_changed",
                "pr_status", "related_issue_number", "failure_rounds"):
        assert card["diagnosis"]["facts"][key] == lcard["diagnosis"]["facts"][key]
    assert card["diagnosis"] == lcard["diagnosis"]


def test_read_your_writes_after_raw_event_write_and_disposition(route_env):
    route_env["insert_event"](901, status="completed")
    cur = route_env["conn"].cursor()
    _flush_summary(cur, REPO_KEYS)
    route_env["conn"].commit()
    first = route_env["call_route"](q="pr-901", page=1, per_page=10)
    assert first["issues"][0]["status"] == "completed"

    new_seq = route_env["insert_event"](901, status="failed", payload={"head_sha": "dddd444"})
    _flush_summary(cur, REPO_KEYS)
    route_env["conn"].commit()
    second = route_env["call_route"](q="pr-901", page=1, per_page=10)
    assert second["issues"][0]["status"] == "failed"
    assert second["issues"][0]["pr_seq"] == new_seq

    cur.execute(
        "INSERT INTO grape_t_pr_failure_disposition (id, repo_key, pr_number, event_seq) "
        "VALUES (?,?,?,?)", ("d901", RK_ALIAS, 901, new_seq))
    route_env["conn"].commit()
    S.mark_pr_subscription_dirty(cur, RK_ALIAS, "#pr_901")
    third = route_env["call_route"](q="pr-901", page=1, per_page=10)
    assert third["issues"][0]["status"] == "disposed"


def test_summary_window_failure_falls_back_to_legacy_cards(route_env, monkeypatch):
    route_env["insert_event"](1001, status="failed", title="fallback-card")
    ri._pr_sub_cache_clear()

    def _boom(*a, **k):
        raise RuntimeError("summary window unavailable")

    monkeypatch.setattr(ri, "_load_pr_summary_light_window", _boom)
    monkeypatch.setattr(ri, "_query_pr_subscription_events_via_summary",
                        lambda *a, **k: (None, False))
    out = route_env["call_route"](q="fallback-card", page=1, per_page=10)
    assert [it["issue_number"] for it in out["issues"]] == [1001]
    assert out["issues"][0]["is_pr_event"] is True


def test_hydrate_failure_falls_back_to_legacy_cards(route_env, monkeypatch):
    route_env["insert_event"](1002, status="completed", title="hydrate-card")
    ri._pr_sub_cache_clear()

    def _boom(*a, **k):
        raise RuntimeError("hydrate failed")

    monkeypatch.setattr(ri, "_hydrate_pr_cards_by_numbers", _boom)
    monkeypatch.setattr(ri, "_query_pr_subscription_events_via_summary",
                        lambda *a, **k: (None, False))
    out = route_env["call_route"](q="hydrate-card", page=1, per_page=10)
    assert [it["issue_number"] for it in out["issues"]] == [1002]


def test_list_page_does_not_scan_events_payload(route_env):
    route_env["seed_issues"](2)
    for i in range(1, 31):
        route_env["insert_event"](i)
    c = route_env["conn"].cursor()
    _flush_summary(c, REPO_KEYS)
    route_env["conn"].commit()
    route_env["state"]["events_sql"].clear()
    out = route_env["call_route"](page=1, per_page=5, mode="time", sort_order="desc")
    assert len(out["issues"]) == 5
    sqls = route_env["state"]["events_sql"]
    assert not any("payload" in sql.lower() and "from events" in sql.lower() for sql in sqls)
    assert any("grape_t_pr_subscription_card" in sql for sql in sqls)


def test_light_window_rows_independent_of_event_history(route_env):
    for i in range(1, 31):
        for _ in range(5):
            route_env["insert_event"](i)
    c = route_env["conn"].cursor()
    _flush_summary(c, REPO_KEYS)
    route_env["conn"].commit()
    total_a, rows_a = ri._load_pr_summary_light_window(
        REPO_KEYS, "", set(), 5, 0, "time", "desc")
    for i in range(1, 31):
        for _ in range(15):
            route_env["insert_event"](i)
    _flush_summary(c, REPO_KEYS)
    route_env["conn"].commit()
    total_b, rows_b = ri._load_pr_summary_light_window(
        REPO_KEYS, "", set(), 5, 0, "time", "desc")
    assert total_a == total_b == 30
    assert len(rows_a) == len(rows_b) == 5


def test_light_window_single_flight_dedupes_concurrent_requests(route_env, monkeypatch):
    for i in range(1, 6):
        route_env["insert_event"](i)
    c = route_env["conn"].cursor()
    _flush_summary(c, REPO_KEYS)
    route_env["conn"].commit()
    calls = {"n": 0}
    lock = threading.Lock()
    orig_flush_query = ri._pr_summary_ready_query

    def _slow_flush_query(repo_keys, fn):
        with lock:
            calls["n"] += 1
        threading.Event().wait(0.05)
        return orig_flush_query(repo_keys, fn)

    monkeypatch.setattr(ri, "_pr_summary_ready_query", _slow_flush_query)
    barrier = threading.Barrier(6)
    results = []

    def _worker():
        barrier.wait()
        results.append(ri._load_pr_summary_light_window(
            REPO_KEYS, "", set(), 5, 0, "time", "desc"))

    threads = [threading.Thread(target=_worker) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert calls["n"] == 1, "concurrent identical windows must coalesce into one query"
    assert len(results) == 6
    first = results[0]
    assert all(r[0] == first[0] and r[1] == first[1] for r in results)


def test_mixed_case_repo_key_summary_matches_legacy(route_env):
    mp = route_env["monkeypatch"]
    mixed = "gitcode:Org/Mixed"
    keys = ["org/mixed", "gitcode:org/mixed", mixed]
    mp.setattr(ri, "_repo_keys_of", lambda owner, repo: keys)
    route_env["insert_event"](501, repo_key=mixed)
    c = route_env["conn"].cursor()
    _flush_summary(c, keys)
    route_env["conn"].commit()
    out = route_env["call_route"](page=1, per_page=10)
    nums = [it["issue_number"] for it in out["issues"]]
    assert 501 in nums
    legacy = route_env["call_route"](legacy=True, page=1, per_page=10)
    assert [it["issue_number"] for it in legacy["issues"]] == nums
    assert legacy["total"] == out["total"]


def test_list_route_never_mutates_summary_or_waits_for_backfill(route_env, monkeypatch):
    import src.kernel.owner_db as owner_db

    route_env["insert_event"](1101, status="completed", title="uninit-card")
    cur = route_env["conn"].cursor()
    route_env["conn"].commit()
    monkeypatch.setattr(owner_db, "db_pair",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("request path must not take db_pair write lock")))
    monkeypatch.setattr(S, "drain_pr_summary_maintenance_once",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("request path must not run maintenance")))
    route_env["state"]["events_sql"].clear()
    out = route_env["call_route"](q="uninit-card", page=1, per_page=10)
    assert [it["issue_number"] for it in out["issues"]] == [1101]
    sqls = " ".join(route_env["state"]["events_sql"]).lower()
    assert "insert into grape_t_pr_subscription" not in sqls
    assert "update grape_t_pr_subscription" not in sqls
    assert "delete from grape_t_pr_subscription" not in sqls

    S.ensure_schema(cur)
    S.initialize_scope_batch(cur, S.repo_scope(RK), max_prs=100)
    route_env["conn"].commit()
    route_env["insert_event"](1101, status="failed", title="dirty-card")
    route_env["state"]["events_sql"].clear()
    stale = route_env["call_route"](page=1, per_page=10)
    sqls = " ".join(route_env["state"]["events_sql"]).lower()
    assert "insert into grape_t_pr_subscription" not in sqls
    assert "update grape_t_pr_subscription" not in sqls
    assert "delete from grape_t_pr_subscription" not in sqls
    assert stale["issues"][0]["status"] == "completed"

    flushed = S.flush_dirty_scope_batch(cur, S.repo_scope(RK), max_prs=100)
    route_env["conn"].commit()
    assert flushed["changed"] is True
    fresh = route_env["call_route"](page=1, per_page=10)
    assert fresh["issues"][0]["status"] == "failed"


def test_pr_list_cache_token_reads_owner_and_repo_from_kwargs(route_env):
    pos = ri._pr_list_cache_token(("org", "i7799"), {})
    kw = ri._pr_list_cache_token((), {"owner": "org", "repo": "i7799"})
    assert kw == pos
    assert kw[1] is not None


def test_c_tier_alerts_cover_route_p95_and_summary_rows():
    from pathlib import Path
    import yaml
    path = Path(__file__).resolve().parents[2] / "deploy" / "alerts.yml"
    with open(path, encoding="utf-8") as fh:
        doc = yaml.safe_load(fh) or {}
    rules = {}
    for group in doc.get("groups") or []:
        for rule in group.get("rules") or []:
            if rule.get("alert"):
                rules[rule["alert"]] = rule
    assert "GrapeIssueListP95High" in rules
    assert "GrapeIssueListPrSummaryRowsHigh" in rules
    p95_expr = str(rules["GrapeIssueListP95High"].get("expr") or "")
    rows_expr = str(rules["GrapeIssueListPrSummaryRowsHigh"].get("expr") or "")
    assert "/api/issues/{owner}/{repo}" in p95_expr
    assert "grape_runtime_issues_pr_summary_rows_bucket" in rows_expr
