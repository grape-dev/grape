"""Issue #7865：一期慢接口治理（dashboard / obs overview / alerts / slo）回归。"""
from datetime import datetime, timedelta, timezone

import pytest

from src.domains.insight.observability import alerts as AL
from src.domains.insight.observability import metric_rollup as MR
from src.domains.insight.observability import overview as OV
from src.domains.insight.observability import slo as SLO


def _iso(dt):
    return dt.isoformat()


def _clean_tasks():
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id LIKE 't_7865_%'")
        c.execute("DELETE FROM obs_metric_rollup WHERE dim_key LIKE 'repo:org/7865-%'")
        c.execute("DELETE FROM obs_slo WHERE name LIKE '__t7865_%'")
        db.commit()


def test_task_rows_window_filter_keeps_active_and_drops_old():
    from src.kernel.session_manager import db, db_lock
    from src.domains.runtime.public import obs_overview_task_rows_any
    _clean_tasks()
    now = datetime.now(timezone.utc)
    old = _iso(now - timedelta(days=5))
    with db_lock:
        c = db.cursor()
        rows = [
            ("t_7865_old_done", "completed", "repo:org/7865-a", "coding", old, old, old),
            ("t_7865_recent_done", "completed", "repo:org/7865-a", "coding",
             old, old, _iso(now - timedelta(minutes=5))),
            ("t_7865_old_queued", "queued", "repo:org/7865-a", "coding", old, None, None),
        ]
        for r in rows:
            c.execute(
                "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, prompt, repo_key,"
                " agent_type, user_id, status, created_at, started_at, completed_at)"
                " VALUES (?,?,1,'p',?,'coding',1,?,?,?,?)",
                (r[0], "s-" + r[0], r[2], r[1], r[4], r[5], r[6]))
        db.commit()
    since = _iso(now - timedelta(hours=1)).replace("+00:00", " ")[:19]
    keys = sorted(r[0] for r in obs_overview_task_rows_any(
        ["repo:org/7865-a"], since=since))
    assert keys == ["t_7865_old_queued", "t_7865_recent_done"], keys
    assert len(obs_overview_task_rows_any(["repo:org/7865-a"])) == 3
    _clean_tasks()


def test_recent_events_by_agent_types_limits_per_type():
    from src.kernel.session_manager import db, db_lock
    from src.domains.runtime.public import recent_events_by_agent_types_any
    repo = "gitcode:org/7865-events"
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key=?", (repo,))
        for i in range(4):
            for at in ("coding", "qa"):
                c.execute(
                    "INSERT INTO events (repo_key, seq, event_type, agent_type, title, summary,"
                    " status, created_at) VALUES (?,?,?,?,?,?,?,?)",
                    (repo, 786500 + i + (100 if at == "qa" else 0), "a2a_event", at,
                     f"t{i}", f"s{i}", "completed", _iso(datetime.now(timezone.utc))))
        db.commit()
    try:
        rows = recent_events_by_agent_types_any([repo], ["coding", "qa"], 2)
        by_type = {}
        for r in rows:
            by_type.setdefault(r[2], []).append(r[0])
        assert len(by_type["coding"]) == 2 and len(by_type["qa"]) == 2
        assert max(by_type["coding"]) >= 786502 and max(by_type["qa"]) >= 786602
    finally:
        with db_lock:
            db.cursor().execute("DELETE FROM events WHERE repo_key=?", (repo,))
            db.commit()


def test_overview_usage_aggregates_by_model_and_bucket():
    from src.kernel.session_manager import db, db_lock
    uid = 7865
    repo = "gitcode:org/7865-usage"
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM user_repos WHERE user_id=?", (uid,))
        c.execute("DELETE FROM obs_llm_usage WHERE task_id LIKE 't_7865u_%'")
        c.execute("INSERT OR REPLACE INTO user_repos (user_id, repo_key, owner, name, is_admin,"
                  " is_join) VALUES (?,?,?,?,1,1)", (uid, repo, "org", "7865-usage"))
        now = datetime.now(timezone.utc)
        for i in range(3):
            c.execute(
                "INSERT INTO obs_llm_usage (dedup_key, task_id, seq, turn, source, repo_key,"
                " model_key, input_tokens, output_tokens, created_at, updated_at)"
                " VALUES (?,?,?,0,'hermes',?,?,100,10,?,?)",
                (f"t_7865u_{i}:1", f"t_7865u_{i}", 1, repo, "glm-5.3",
                 _iso(now - timedelta(minutes=2)), _iso(now)))
        db.commit()
    try:
        got = OV.build_overview({"id": uid, "username": "u7865", "org_id": 0}, range_str="24h")
        assert got["kpis"]["tokens"] == 330, got["kpis"]
        ms = got["charts"]["model_share"]
        assert ms and ms[0]["model"] == "glm-5.3" and ms[0]["tokens"] == 330
    finally:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM user_repos WHERE user_id=?", (uid,))
            c.execute("DELETE FROM obs_llm_usage WHERE task_id LIKE 't_7865u_%'")
            db.commit()


def test_overview_usage_preserves_second_precision():
    from src.kernel.session_manager import db, db_lock
    repo = "gitcode:org/7865-sec"
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM obs_llm_usage WHERE repo_key=?", (repo,))
        rows = [
            ("t_7865s_a:1", "t_7865s_a", "2026-12-24T10:00:45.123456+00:00", 100),
            ("t_7865s_b:1", "t_7865s_b", "2026-12-24 10:00:47", 200),
        ]
        for dedup, tid, ts, tokens in rows:
            c.execute(
                "INSERT INTO obs_llm_usage (dedup_key, task_id, seq, turn, source, repo_key,"
                " model_key, input_tokens, output_tokens, created_at, updated_at)"
                " VALUES (?,?,1,0,'hermes',?,?,?,0,?,?)",
                (dedup, tid, repo, "glm-5.3", tokens, ts, ts))
        db.commit()
    try:
        got = OV._fetch_usage([repo])
        by_ts = {r["created_at"]: r["input_tokens"] for r in got}
        assert by_ts == {
            "2026-12-24T10:00:45.123456+00:00": 100,
            "2026-12-24 10:00:47": 200,
        }, got
    finally:
        with db_lock:
            db.cursor().execute("DELETE FROM obs_llm_usage WHERE repo_key=?", (repo,))
            db.commit()


def test_slo_list_summaries_global_scope_with_repo_keeps_repo_dim():
    SLO.create_slo("__t7865_gs", SLO.SLI_SUCCESS, scope_type="repo",
                   scope_key="org/7865-gs-repo", target=0.99, window_days=30)
    try:
        out = SLO.list_summaries(global_scope=True, repo="org/7865-gs-repo")
        hit = [s for s in out if s["name"] == "__t7865_gs"]
        assert hit and hit[0]["dim_keys"] == ["repo:gitcode:org/7865-gs-repo"], hit
    finally:
        _clean_tasks()


def test_slo_list_series_query_decoupled_from_slo_count(monkeypatch):
    from src.kernel.session_manager import db, db_lock
    uid = 7865
    repo = "gitcode:org/7865-slo"
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM user_repos WHERE user_id=?", (uid,))
        c.execute("INSERT OR REPLACE INTO user_repos (user_id, repo_key, owner, name, is_admin,"
                  " is_join) VALUES (?,?,?,?,1,1)", (uid, repo, "org", "7865-slo"))
        db.commit()
    _clean_tasks()
    for i in range(6):
        SLO.create_slo(f"__t7865_s{i}", SLO.SLI_SUCCESS, target=0.99,
                       window_days=30 if i % 2 == 0 else 7)
    calls = {"n": 0}
    orig = MR.series_multi

    def _spy(*a, **k):
        calls["n"] += 1
        return orig(*a, **k)

    monkeypatch.setattr(MR, "series_multi", _spy)
    visible_calls = {"n": 0}
    orig_visible = OV.visible_repo_keys

    def _visible_spy(user):
        visible_calls["n"] += 1
        return orig_visible(user)

    monkeypatch.setattr(OV, "visible_repo_keys", _visible_spy)
    user = {"id": uid, "username": "u7865", "org_id": 0}
    try:
        out = SLO.list_summaries(user=user, repo="org/7865-slo")
        assert len(out) >= 6
        assert calls["n"] == 1, calls
        assert visible_calls["n"] == 1, visible_calls
        assert all(s["dim_keys"] == [f"repo:{repo}"] for s in out)
    finally:
        with db_lock:
            db.cursor().execute("DELETE FROM user_repos WHERE user_id=?", (uid,))
            db.commit()
        _clean_tasks()


def test_slo_unauthorized_repo_raises_not_visible(monkeypatch):
    from src.domains.insight.observability.overview import RepoNotVisible
    monkeypatch.setattr(OV, "visible_repo_keys", lambda user: ["gitcode:org/allowed"])
    try:
        SLO.repo_dims("org/forbidden", user={"id": 1}, check_visible=True)
        assert False
    except RepoNotVisible:
        pass
    try:
        SLO.list_summaries(user={"id": 1}, repo="org/forbidden")
        assert False
    except RepoNotVisible:
        pass


def test_alerts_empty_scope_degrades_to_empty(monkeypatch):
    monkeypatch.setattr(OV, "visible_repo_keys", lambda user: [])
    user = {"id": 1, "username": "u", "org_id": 0}
    scope = AL.alert_scope(user)
    assert scope.empty is True
    summary = AL.firing_summary(user, scope=scope)
    assert summary["firing"] == 0 and summary["latest"] is None
    assert AL.list_events(user, scope=scope) == []
    try:
        AL.alert_scope(user, repo="org/forbidden")
        assert False
    except OV.RepoNotVisible:
        pass


def test_overview_rollup_fallback_marks_live_and_stale(monkeypatch):
    from src.kernel.session_manager import db, db_lock
    uid = 7865
    repo = "gitcode:org/7865-fallback"
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM user_repos WHERE user_id=?", (uid,))
        c.execute("INSERT OR REPLACE INTO user_repos (user_id, repo_key, owner, name, is_admin,"
                  " is_join) VALUES (?,?,?,?,1,1)", (uid, repo, "org", "7865-fallback"))
        db.commit()
    try:
        monkeypatch.setattr(MR, "overview_trends", lambda *a, **k: None)
        user = {"id": uid, "username": "u7865", "org_id": 0}
        got = OV.build_overview(user, repo="org/7865-fallback", range_str="1h")
        assert got["charts"]["source"] == "live"
        assert got["charts"].get("stale_reason") in ("rollup_lag", "event_write_failure")
        assert got["kpis"]["tokens"] == 0
    finally:
        with db_lock:
            db.cursor().execute("DELETE FROM user_repos WHERE user_id=?", (uid,))
            db.commit()


def test_overview_fetches_run_once_in_parallel(monkeypatch):
    import threading
    from src.kernel.session_manager import db, db_lock
    uid = 7866
    repo = "gitcode:org/7865-par"
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM user_repos WHERE user_id=?", (uid,))
        c.execute("INSERT OR REPLACE INTO user_repos (user_id, repo_key, owner, name, is_admin,"
                  " is_join) VALUES (?,?,?,?,1,1)", (uid, repo, "org", "7865-par"))
        db.commit()
    counts = {"tasks": 0, "usage": 0, "engines": 0}
    tids = set()
    orig_tasks, orig_usage, orig_engines = OV._fetch_tasks, OV._fetch_usage, OV._fetch_engines

    def _tasks(repo_keys, since=""):
        counts["tasks"] += 1
        tids.add(threading.get_ident())
        return []

    def _usage(repo_keys, since=""):
        counts["usage"] += 1
        tids.add(threading.get_ident())
        return []

    def _engines(user, repo_keys):
        counts["engines"] += 1
        tids.add(threading.get_ident())
        return 0, 0

    monkeypatch.setattr(OV, "_fetch_tasks", _tasks)
    monkeypatch.setattr(OV, "_fetch_usage", _usage)
    monkeypatch.setattr(OV, "_fetch_engines", _engines)
    try:
        user = {"id": uid, "username": "u7866", "org_id": 0}
        OV.build_overview(user, repo="org/7865-par", range_str="1h")
        assert counts == {"tasks": 1, "usage": 1, "engines": 1}, counts
        assert threading.get_ident() not in tids
    finally:
        with db_lock:
            db.cursor().execute("DELETE FROM user_repos WHERE user_id=?", (uid,))
            db.commit()


def test_dashboard_meta_cache_bounded_and_thread_safe():
    from src.domains.insight.routes import dashboard as DB
    import threading
    DB._META_CACHE.clear()
    for i in range(DB._META_CACHE_MAX + 20):
        DB._meta_cache_put(("k", i), i)
    assert len(DB._META_CACHE) <= DB._META_CACHE_MAX
    assert DB._meta_cache_get(("k", 0))[1] is False
    errs = []

    def _worker(n):
        try:
            for i in range(50):
                DB._meta_cache_put(("t", n, i), i)
                DB._meta_cache_get(("t", n, i))
        except Exception as e:
            errs.append(e)

    threads = [threading.Thread(target=_worker, args=(n,)) for n in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errs
    DB._META_CACHE.clear()


def test_dashboard_recent_events_single_query_returns_both(monkeypatch):
    from src.kernel.session_manager import db, db_lock
    from src.domains.runtime.public import dashboard_recent_events_any
    repo = "gitcode:org/7865-dash"
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key=?", (repo,))
        for i in range(4):
            for at in ("coding", "qa"):
                c.execute(
                    "INSERT INTO events (repo_key, seq, event_type, agent_type, title, summary,"
                    " status, created_at) VALUES (?,?,?,?,?,?,?,?)",
                    (repo, 786600 + i + (100 if at == "qa" else 0), "a2a_event", at,
                     f"t{i}", f"s{i}", "completed", _iso(datetime.now(timezone.utc))))
        db.commit()
    try:
        got = dashboard_recent_events_any([repo], ["coding", "qa"], 2, 3)
        assert len(got["overall"]) == 3
        assert len(got["by_type"]) == 4
    finally:
        with db_lock:
            db.cursor().execute("DELETE FROM events WHERE repo_key=?", (repo,))
            db.commit()


def test_obs_alerts_parses_scope_once(monkeypatch):
    from src.domains.insight.observability import overview as _ov
    calls = {"n": 0}
    orig_scope = AL._scope_branches

    def _spy(user, repo=""):
        calls["n"] += 1
        return orig_scope(user, repo)

    monkeypatch.setattr(AL, "_scope_branches", _spy)
    monkeypatch.setattr(_ov, "visible_repo_keys", lambda user: [])
    from src.domains.insight.routes.observability import obs_alerts
    body = obs_alerts(user={"id": 1, "username": "u", "org_id": 0})
    assert calls["n"] == 1, calls
    assert body["summary"]["firing"] == 0 and body["events"] == []