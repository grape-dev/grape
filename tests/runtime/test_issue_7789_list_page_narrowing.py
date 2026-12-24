"""Issue #7789: paged issues_list narrows aggregation to the returned page.

Covers the three behaviors that keep repo-level list queries from scanning the
whole repository on large repos:
1. attachment batch reads reuse the repo-level map (one OBS list shared by the
   page and all board columns) rather than N per-issue prefix lists;
2. paged list fetches PR subscription cards in light mode for merge/sort, then
   hydrates only PR numbers that land on the page;
3. fields=basic returns the check-dup projection without event/stage/attachment
   enrichment or PR heavy hydration.
"""
from __future__ import annotations

import contextlib
import sqlite3
import threading

import pytest


REPO = "gitcode:own/repo7789"
ISSUE_NUMBERS = ["1", "2", "3"]


class _RecordingObs:
    def __init__(self, keys):
        self.keys = keys
        self.prefixes = []

    def list_objects_with_meta(self, prefix, cursor="", limit=1000):
        self.prefixes.append(prefix)
        return [{"key": k, "size": 5} for k in self.keys if k.startswith(prefix)], None

    def temporary_url(self, key, expires=300):
        return f"https://obs.example/{key}?Expires={expires}"


def test_attachment_batch_queries_repo_prefix_once(monkeypatch):
    import src.domains.runtime.routes.issues as ri
    import src.domains.runtime.storage as storage_mod

    keys = [f"issue_attachments/own/repo7789/{n}/f.md" for n in ISSUE_NUMBERS]
    fake = _RecordingObs(keys)
    monkeypatch.setattr(storage_mod, "get_storage", lambda: fake)
    ri._ATTACH_CACHE.clear()

    batch = ri._issue_attachments_batch_uncached([REPO])

    assert sorted(batch) == ISSUE_NUMBERS
    assert len(fake.prefixes) == 1
    assert fake.prefixes[0] == "issue_attachments/own/repo7789/"


def test_repo_attachment_map_shared_across_board_columns(monkeypatch):
    import src.domains.runtime.routes.issues as ri
    import src.domains.runtime.storage as storage_mod

    keys = [f"issue_attachments/own/repo7789/{n}/f.md" for n in ISSUE_NUMBERS]
    fake = _RecordingObs(keys)
    monkeypatch.setattr(storage_mod, "get_storage", lambda: fake)
    ri._ATTACH_CACHE.clear()

    # 7 board columns open concurrently: all must share ONE repo-level OBS scan
    results = []
    errs = []
    barrier = threading.Barrier(7)

    def _col():
        try:
            barrier.wait(timeout=5)
            results.append(ri._issue_attachments_batch([REPO]))
        except Exception as exc:  # pragma: no cover
            errs.append(exc)

    threads = [threading.Thread(target=_col) for _ in range(7)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=10)

    assert not errs
    assert len(results) == 7
    assert all(list(r) == ISSUE_NUMBERS for r in results)
    assert len(fake.prefixes) == 1
    assert fake.prefixes[0] == "issue_attachments/own/repo7789/"


def test_repo_list_cache_does_not_serialize_distinct_keys(monkeypatch):
    import time
    import src.domains.runtime.routes.issues as ri

    monkeypatch.setattr(ri, "_pr_list_cache_token", lambda args, kwargs: ("tok", False))
    monkeypatch.setattr(ri, "_cached_list_is_current", lambda res: True)
    active = []
    peak = [0]
    lock = threading.Lock()

    @ri._cached_repo_list(5.0)
    def fn(owner, repo, user=None):
        with lock:
            active.append(1)
            peak[0] = max(peak[0], len(active))
        time.sleep(0.25)
        with lock:
            active.pop()
        return {"owner": owner, "repo": repo}

    barrier = threading.Barrier(2)
    out = []

    def _call(owner):
        barrier.wait(timeout=5)
        out.append(fn(owner, "repo", user={"id": 1}))

    ts = [threading.Thread(target=_call, args=(o,)) for o in ("own/a", "own/b")]
    for t in ts:
        t.start()
    for t in ts:
        t.join(timeout=10)
    assert peak[0] == 2, "distinct list cache keys must not serialize under one process lock"
    assert {r["owner"] for r in out} == {"own/a", "own/b"}


def test_repo_list_cache_single_flights_same_key(monkeypatch):
    import time
    import src.domains.runtime.routes.issues as ri

    monkeypatch.setattr(ri, "_pr_list_cache_token", lambda args, kwargs: ("tok", False))
    monkeypatch.setattr(ri, "_cached_list_is_current", lambda res: True)
    calls = []
    lock = threading.Lock()

    @ri._cached_repo_list(5.0)
    def fn(owner, repo, user=None):
        with lock:
            calls.append(1)
        time.sleep(0.2)
        return {"owner": owner, "repo": repo}

    barrier = threading.Barrier(4)
    out = []

    def _call():
        barrier.wait(timeout=5)
        out.append(fn("own/a", "repo", user={"id": 1}))

    ts = [threading.Thread(target=_call) for _ in range(4)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(timeout=10)
    assert len(calls) == 1
    assert len(out) == 4 and all(r == {"owner": "own/a", "repo": "repo"} for r in out)


def test_paged_list_uses_repo_attachment_map_and_narrows_events_pr(monkeypatch):
    import src.domains.runtime.issues_center as ic
    import src.domains.mgmt.user.org_db as orgdb
    import src.domains.runtime.routes.issues as ri

    items = [
        {"id": 1, "repo_key": REPO, "issue_number": 1, "number": 1,
         "title": "issue-1", "status": "active", "created_at": "2026-01-05 00:00:00"},
        {"id": 2, "repo_key": REPO, "issue_number": 2, "number": 2,
         "title": "issue-2", "status": "active", "created_at": "2026-01-02 00:00:00"},
    ]
    light_cards = [
        {"id": -10, "issue_number": 10, "number": 10, "title": "PR 10", "status": "completed",
         "created_at": "2026-01-04 00:00:00", "state": "closed", "is_pr_event": True},
        {"id": -11, "issue_number": 11, "number": 11, "title": "PR 11", "status": "completed",
         "created_at": "2026-01-01 00:00:00", "state": "closed", "is_pr_event": True},
    ]
    full_page_card = dict(light_cards[0], qa_history=[{"seq": 99}], hydrated=True)
    calls = {"attach": [], "events": [], "stage": [], "pr": []}

    monkeypatch.setattr(ri, "_repo_keys_of", lambda o, r: [REPO])
    monkeypatch.setattr(ri, "_PR_SUMMARY_WINDOW_ENABLED", False)
    monkeypatch.setattr(ri, "guard_repo_read", lambda *a, **k: None)
    monkeypatch.setattr(ic, "_query_tasks", lambda *a, **k: list(items))
    monkeypatch.setattr(ri, "_count_issues", lambda where, params, label="": len(items))
    monkeypatch.setattr(ri, "_list_events_by_issue",
                        lambda ks, numbers=None: calls["events"].append(list(numbers or [])) or {})
    monkeypatch.setattr(ri, "_issue_stage_map",
                        lambda ks, numbers=None, include_detail=False: calls["stage"].append(list(numbers or [])) or {})
    monkeypatch.setattr(ri, "_issue_attachments_batch",
                        lambda ks: calls["attach"].append(None) or {})
    monkeypatch.setattr(ri, "_repo_scene_options", lambda o, r, q="": [])
    monkeypatch.setattr(ic, "_build_assignee_filter", lambda a, clauses, params: None)
    monkeypatch.setattr(ic, "_build_creator_filter", lambda a, clauses, params: None)
    monkeypatch.setattr(orgdb, "is_org_personal", lambda org_id: True)

    def _pr(ks, cache=False, light=False, pr_numbers=None):
        calls["pr"].append({"light": light, "pr_numbers": pr_numbers})
        if light:
            return [dict(c) for c in light_cards]
        return [dict(full_page_card)] if pr_numbers == [10] else []

    monkeypatch.setattr(ri, "_query_pr_subscription_events", _pr)

    out = ri.list_repo_issues(
        "own", "repo7789", status="", sort_order="desc", mode="time",
        assignees="", creators="", q="", statuses="", scene_id="",
        page=1, per_page=2, recent_terminal=None, include_deleted=0,
        include_synthetic=0, fields="full", user={"id": 1, "org_id": 0})

    assert calls["attach"] == [None]
    assert calls["events"] == [["1"]]
    assert calls["stage"] == [["1"]]
    assert calls["pr"] == [
        {"light": True, "pr_numbers": None},
        {"light": False, "pr_numbers": [10]},
    ]
    assert [it.get("number") for it in out["issues"]] == [1, 10]
    pr_rows = [it for it in out["issues"] if it.get("is_pr_event")]
    assert pr_rows and pr_rows[0].get("hydrated") is True
    assert pr_rows[0]["qa_history"] == [{"seq": 99}]


def test_basic_fields_projection_skips_heavy_enrichment(monkeypatch):
    import src.domains.runtime.issues_center as ic
    import src.domains.mgmt.user.org_db as orgdb
    import src.domains.runtime.routes.issues as ri

    items = [{"id": 1, "repo_key": REPO, "issue_number": 7, "number": 7,
              "title": "dup-check", "state": "open", "status": "active",
              "created_at": "2026-01-05 00:00:00"}]
    pr_calls = []

    monkeypatch.setattr(ri, "_repo_keys_of", lambda o, r: [REPO])
    monkeypatch.setattr(ri, "_PR_SUMMARY_WINDOW_ENABLED", False)
    monkeypatch.setattr(ri, "guard_repo_read", lambda *a, **k: None)
    monkeypatch.setattr(ic, "_query_tasks", lambda *a, **k: list(items))
    monkeypatch.setattr(ri, "_count_issues", lambda where, params, label="": 1)
    monkeypatch.setattr(ri, "_repo_scene_options", lambda o, r, q="": [])
    monkeypatch.setattr(ic, "_build_assignee_filter", lambda a, clauses, params: None)
    monkeypatch.setattr(ic, "_build_creator_filter", lambda a, clauses, params: None)
    monkeypatch.setattr(orgdb, "is_org_personal", lambda org_id: True)

    def _heavy(*a, **k):
        raise AssertionError("fields=basic must not run heavy list enrichment")

    monkeypatch.setattr(ri, "_list_events_by_issue", _heavy)
    monkeypatch.setattr(ri, "_issue_stage_map", _heavy)
    monkeypatch.setattr(ri, "_issue_attachments_batch", _heavy)

    def _pr(ks, cache=False, light=False, pr_numbers=None):
        pr_calls.append({"light": light, "pr_numbers": pr_numbers})
        return [{"id": -8, "issue_number": 8, "number": 8, "title": "PR 8",
                 "state": "closed", "status": "completed",
                 "created_at": "2026-01-04 00:00:00", "is_pr_event": True}]

    monkeypatch.setattr(ri, "_query_pr_subscription_events", _pr)

    out = ri.list_repo_issues(
        "own", "repo7789", status="", sort_order="desc", mode="time",
        assignees="", creators="", q="", statuses="", scene_id="",
        page=1, per_page=50, recent_terminal=None, include_deleted=0,
        include_synthetic=0, fields="basic", user={"id": 1, "org_id": 0})

    assert pr_calls == [{"light": True, "pr_numbers": None}]
    assert out["issues"] == [
        {"number": 7, "title": "dup-check", "state": "open", "status": "active"},
        {"number": 8, "title": "PR 8", "state": "closed", "status": "completed"},
    ]


def test_attachment_batch_local_backend_returns_repo_map(tmp_path, monkeypatch):
    import src.domains.runtime.issues_center as ic
    import src.domains.runtime.routes.issues as ri
    import src.domains.runtime.storage as storage_mod

    base = tmp_path / "attachments"
    (base / "1").mkdir(parents=True)
    (base / "2").mkdir(parents=True)
    (base / "1" / "a.md").write_text("a", encoding="utf-8")
    (base / "2" / "b.md").write_text("b", encoding="utf-8")
    monkeypatch.setattr(storage_mod, "get_storage", lambda: None)
    monkeypatch.setattr(ic, "_attach_base_dir", lambda owner, rname, num="": str(base))
    ri._ATTACH_CACHE.clear()

    batch = ri._issue_attachments_batch_uncached(["gitcode:own/repo7789"])

    assert sorted(batch) == ["1", "2"]
    assert [it["filename"] for it in batch["1"]] == ["a.md"]
    assert [it["filename"] for it in batch["2"]] == ["b.md"]


_PATCH_DB_MODULES = (
    "src.kernel.session_manager", "src.domains.runtime.event_store",
    "src.domains.runtime.pipeline.event_pipeline", "src.domains.mgmt.user.db",
    "src.api.session_store", "src.domains.runtime.issues_center",
    "src.api.db_setup", "src.domains.runtime.routes.events",
    "src.api.token_resolver", "src.domains.runtime.routes.issues",
)
PR_DB_RK = "gitcode:test/issue7789pr"


@pytest.fixture
def _pr_db(monkeypatch):
    import sys
    import src.api.db_setup as dbs
    import src.kernel.bulk_read as bulk
    import src.domains.mgmt.user.db as mg_db
    import src.domains.runtime.db_read as db_read

    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = None
    lock = threading.RLock()
    for name in _PATCH_DB_MODULES:
        mod = sys.modules.get(name)
        if mod is None:
            continue
        monkeypatch.setattr(mod, "db", conn, raising=False)
        monkeypatch.setattr(mod, "db_lock", lock, raising=False)
    mg_db.init_db()
    dbs.init_database()

    @contextlib.contextmanager
    def _fake_reader(domain=""):
        cur = conn.cursor()
        try:
            yield cur
        finally:
            cur.close()

    monkeypatch.setattr(bulk, "reader", _fake_reader)
    monkeypatch.setattr(db_read, "_thread_reader_conn", lambda: conn)
    with lock:
        conn.execute(
            "INSERT OR REPLACE INTO managed_repos (repo_key, repo_owner, repo_name, full_name) "
            "VALUES (?,?,?,?)", (PR_DB_RK, "test", "issue7789pr", "test/issue7789pr"))
        conn.commit()
    yield conn
    conn.close()


def _seed_pr_events(conn):
    with conn:
        for pr_num, status, title in ((1, "failed", "PR1 failed"), (2, "completed", "PR2 done")):
            conn.execute(
                "INSERT INTO events (repo_key, issue_id, event_type, agent_type, title, "
                "status, result, scene_id) VALUES (?,?,?,?,?,?,?,?)",
                (PR_DB_RK, f"#pr_{pr_num}_scene", "a2a_event", "qa", title,
                 status, "{\"conclusion\": \"ok\"}", "scene"))
    rows = conn.execute(
        "SELECT seq, issue_id FROM events WHERE repo_key=? ORDER BY seq", (PR_DB_RK,)).fetchall()
    return {iid: seq for seq, iid in rows}


def test_light_query_narrows_pr_sql_and_skips_version_parse(_pr_db, monkeypatch):
    import src.domains.runtime.routes.issues as ri

    _seed_pr_events(_pr_db)

    def _no_version_parse(*a, **k):
        raise AssertionError("light=True must not parse per-event versions")

    monkeypatch.setattr(ri, "_pr_versions_from_event", _no_version_parse)
    cards = ri._query_pr_subscription_events([PR_DB_RK], light=True, pr_numbers=[1])

    assert [c["number"] for c in cards] == [1]
    assert cards[0]["status"] == "failed"
    assert cards[0]["qa_history"] == []


def test_light_query_disposed_parity_and_uses_separate_cache_key(_pr_db, monkeypatch):
    import src.domains.runtime.routes.issues as ri

    seqs = _seed_pr_events(_pr_db)
    with _pr_db:
        _pr_db.execute(
            "INSERT INTO grape_t_pr_failure_disposition "
            "(id, repo_key, pr_number, event_seq, scene_id, action, reason, evidence, actor) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            ("disp-1", PR_DB_RK, 1, seqs["#pr_1_scene"], "scene", "mark_disposed",
             "verified", "", "owner"))

    light = ri._query_pr_subscription_events([PR_DB_RK], cache=True, light=True)
    light_pr1 = next(c for c in light if c["number"] == 1)
    assert light_pr1["status"] == "disposed"
    assert light_pr1["disposed"] is True
    assert light_pr1["qa_history"] == []

    full = ri._query_pr_subscription_events([PR_DB_RK], cache=True, light=False)
    full_pr1 = next(c for c in full if c["number"] == 1)
    assert full_pr1["status"] == "disposed"
    assert full_pr1["qa_history"] and full_pr1["qa_history"][0].get("seq")

    narrowed = ri._query_pr_subscription_events(
        [PR_DB_RK], cache=True, light=True, pr_numbers=[2])
    assert [c["number"] for c in narrowed] == [2]


def test_basic_fields_bypasses_stale_list_cache(monkeypatch):
    import src.domains.runtime.issues_center as ic
    import src.domains.mgmt.user.org_db as orgdb
    import src.domains.runtime.routes.issues as ri

    state = {"status": "active", "calls": 0}

    def _tasks(*a, **k):
        state["calls"] += 1
        return [{"id": 1, "repo_key": REPO, "issue_number": 31, "number": 31,
                 "title": "dup", "state": "open", "status": state["status"],
                 "created_at": "2026-01-05 00:00:00"}]

    monkeypatch.setattr(ri, "_repo_keys_of", lambda o, r: [REPO])
    monkeypatch.setattr(ri, "guard_repo_read", lambda *a, **k: None)
    monkeypatch.setattr(ic, "_query_tasks", _tasks)
    monkeypatch.setattr(ri, "_count_issues", lambda where, params, label="": 1)
    monkeypatch.setattr(ri, "_repo_scene_options", lambda o, r, q="": [])
    monkeypatch.setattr(ri, "_query_pr_subscription_events",
                        lambda *a, **k: [])
    monkeypatch.setattr(ic, "_build_assignee_filter", lambda a, clauses, params: None)
    monkeypatch.setattr(ic, "_build_creator_filter", lambda a, clauses, params: None)
    monkeypatch.setattr(orgdb, "is_org_personal", lambda org_id: True)

    params = dict(status="", sort_order="desc", mode="time", assignees="", creators="",
                  q="", statuses="", scene_id="", page=1, per_page=50,
                  recent_terminal=None, include_deleted=0, include_synthetic=0,
                  fields="basic", user={"id": 1, "org_id": 0})
    first = ri.list_repo_issues("own", "repo7789basic", **params)
    assert first["issues"] == [
        {"number": 31, "title": "dup", "state": "open", "status": "active"}]

    state["status"] = "pending_review"
    second = ri.list_repo_issues("own", "repo7789basic", **params)
    assert second["issues"][0]["status"] == "pending_review"
    assert state["calls"] == 2


def test_attachment_batch_timeout_warns_and_serves_uncached(monkeypatch, caplog):
    import src.domains.runtime.routes.issues as ri

    ri._ATTACH_CACHE.clear()
    key = (tuple(sorted([REPO])),)
    ri._ATTACH_INFLIGHT[key] = {
        "event": threading.Event(), "result": None, "error": None}
    monkeypatch.setattr(ri, "_ATTACH_FLIGHT_WAIT_SECONDS", 0.01)
    calls = []

    def _fresh(ks):
        calls.append(list(ks))
        return {"2": [{"filename": "f.md", "url": "u", "size": 1, "is_image": False}]}

    monkeypatch.setattr(ri, "_issue_attachments_batch_uncached", _fresh)
    out = ri._issue_attachments_batch([REPO])
    assert list(out) == ["2"]
    assert calls == [[REPO]]
    assert "timed out" in caplog.text
    ri._ATTACH_INFLIGHT.pop(key, None)
