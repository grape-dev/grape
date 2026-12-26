import os
import sys
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.domains.insight.observability import alerts as al
from src.domains.insight.observability import events_view as ev

UID = 7801
OTHER_UID = 7802
REPO = "gitcode:org/ev-mine"
OTHER = "gitcode:org/ev-theirs"


def _now():
    return datetime.now(timezone.utc)


def _iso(dt):
    return dt.isoformat()


def _clean():
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        for sql in ("DELETE FROM obs_alert_events",
                    "DELETE FROM audit_logs WHERE event_type='__test_ev_audit'",
                    "DELETE FROM agent_tasks WHERE id LIKE 't_ev_%'",
                    "DELETE FROM events WHERE title LIKE 'ev-test%'",
                    "DELETE FROM runtime_credentials WHERE name LIKE '__test_ev_%'"):
            try:
                c.execute(sql)
            except Exception:
                pass
        try:
            c.execute("DELETE FROM user_repos WHERE user_id IN (?,?)", (UID, OTHER_UID))
        except Exception:
            pass
        db.commit()


def _grant(uid, repo_key):
    from src.kernel.session_manager import db, db_lock
    owner, _, name = repo_key.split(":", 1)[1].partition("/")
    with db_lock:
        c = db.cursor()
        c.execute("INSERT OR REPLACE INTO user_repos (user_id, repo_key, owner, name, is_admin,"
                  " is_join) VALUES (?,?,?,?,1,1)", (uid, repo_key, owner, name))
        db.commit()


def _rule(name):
    return {r["name"]: r for r in al.list_rules()}[name]


def _mk_alert(rule_name, repo_key, status="firing", first_min_ago=5, resolved_min_ago=None,
              level=None, source=None, dim_key=None, metric=None, value=1.0):
    from src.kernel.session_manager import db, db_lock
    r = _rule(rule_name)
    now = _now()
    first = _iso(now - timedelta(minutes=first_min_ago))
    resolved = _iso(now - timedelta(minutes=resolved_min_ago)) if resolved_min_ago is not None else ""
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO obs_alert_events (rule_id, rule_name, level, severity, status,"
                  " source, metric, value, threshold, dim_key, repo_key, first_fired_at,"
                  " last_seen_at, resolved_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (int(r["id"]), rule_name, level or r["level"], r["severity"], status,
                   source or al._event_source(r), metric or r["metric"], value,
                   float(r["threshold"] or 0), dim_key or f"repo:{repo_key}", repo_key,
                   first, _iso(now), resolved))
        db.commit()
        return int(c.lastrowid)


def _mk_task(tid, repo_key, status, started_min_ago=5, completed_min_ago=None, issue_id="#1",
             event_seq=None):
    from src.kernel.session_manager import db, db_lock
    now = _now()
    st = _iso(now - timedelta(minutes=started_min_ago))
    ct = _iso(now - timedelta(minutes=completed_min_ago)) if completed_min_ago is not None else None
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO agent_tasks (id, agent_session_id, runtime_id, prompt, repo_key,"
                  " agent_type, user_id, status, created_at, started_at, completed_at, issue_id,"
                  " event_seq, errors) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (tid, "s-" + tid, 1, "p", repo_key, "coding", UID, status, st, st, ct,
                   issue_id, event_seq, '["pytest failed: 3 errors"]'))
        db.commit()


def _mk_change(repo_key, issue_id="#1", title="ev-test merge", actor="liufei"):
    from src.kernel.session_manager import db, db_lock
    now = _now()
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO events (repo_key, event_type, issue_id, title, actor, duration,"
                  " started_at, completed_at, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                  (repo_key, "pull_request_merged", issue_id, title, actor, 300.0,
                   _iso(now - timedelta(minutes=30)), _iso(now - timedelta(minutes=25)),
                   _iso(now - timedelta(minutes=30))))
        db.commit()


def _mk_audit(event_type="__test_ev_audit"):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("SELECT COALESCE(MAX(seq),0)+1, COALESCE(MAX(curr_hash),'') FROM audit_logs")
        row = c.fetchone() or (1, "")
        seq, prev = int(row[0]), (row[1] or "")
        c.execute("INSERT INTO audit_logs (seq, event_type, user_id, operator_id, ip, detail,"
                  " prev_hash, curr_hash, created_at)"
                  " VALUES (?,?,0,1,'127.0.0.1','{}',?,?,?)",
                  (seq, event_type, prev, f"hash-{seq}", _iso(_now())))
        db.commit()


USER = {"id": UID, "username": "ev-tester", "org_id": 0, "org_role": "owner"}


@pytest.fixture(autouse=True)
def _setup():
    _clean()
    al.seed_rules()
    _grant(UID, REPO)
    _grant(OTHER_UID, OTHER)
    yield
    _clean()



def test_unified_normalizes_all_sources():
    _mk_alert("task_stuck", REPO, first_min_ago=10)
    _mk_alert("task_failure_rate", REPO, status="resolved", first_min_ago=40,
              resolved_min_ago=30)
    _mk_task("t_ev_stuck", REPO, "running", started_min_ago=30)
    _mk_task("t_ev_failed", REPO, "failed", started_min_ago=20, completed_min_ago=15,
             issue_id="#7")
    _mk_change(REPO, issue_id="#7")
    data = ev.unified_events(USER, limit=50)
    srcs = data["by_source"]
    assert srcs.get("monitor") == 2, srcs
    assert srcs.get("task") == 2, srcs
    assert srcs.get("change") == 1, srcs
    assert data["total"] == 5, data["total"]

    starts = [x["started_at"] for x in data["events"]]
    assert starts == sorted(starts, reverse=True), starts

    by_key = {x["key"]: x for x in data["events"]}
    a = [x for x in data["events"] if x["source"] == "monitor" and x["state"] == "firing"][0]
    assert a["ongoing"] is True and 590 <= a["duration_sec"] <= 610, a
    assert a["next_step"] == ["logs"] and a["repo_key"] == REPO
    assert a["ts_kind"] == "interval" and a["outcome"] == "" and a["state_label_key"] == "observability.state.firing"
    assert a["target"] == {"repo_key": REPO, "issue_id": "", "device_id": ""}, a["target"]
    r = [x for x in data["events"] if x["state"] == "resolved"][0]
    assert r["ongoing"] is False and 590 <= r["duration_sec"] <= 610, r
    stuck = [x for x in data["events"]
             if x["source"] == "task" and x["kind"] == "task_stuck"][0]
    failed = [x for x in data["events"] if x["source"] == "task" and x["kind"] == "task_failed"][0]
    assert stuck["task_id"] == "t_ev_stuck" and stuck["state"] == "stuck"
    assert failed["issue_id"] == "#7" and "pytest failed" in (failed.get("detail") or "")
    assert failed["duration_sec"] == 300, failed
    ch = [x for x in data["events"] if x["source"] == "change"][0]
    assert ch["state"] == "done" and ch["issue_id"] == "#7" and ch["next_step"] == ["issue"]
    assert ch["ts_kind"] == "point" and ch["outcome"] == "merged"
    assert ch["target"]["issue_id"] == "#7" and ch["target"]["device_id"] == ""
    assert failed["outcome"] == "failed" and stuck["outcome"] == "stuck"
    assert failed["ts_kind"] == "interval" and failed["ended_at"]
    assert by_key


def _mk_runtime(name, scope="global", last_seen=None):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO runtime_credentials (token_hash, name, device_name, scope,"
                  " owner_name, status, last_seen_at, repo_key, org_id)"
                  " VALUES (?,?,?,?,%s,?,?,?,0)" % "''",
                  ("h-" + name, name, name, scope,
                   "active", _iso(last_seen) if last_seen else None, ""))
        db.commit()
        return int(c.lastrowid)


def test_gap_and_mutation_sources_are_labelled():
    dev = _mk_runtime("__test_ev_dev", scope="global", last_seen=_now() - timedelta(minutes=30))
    _mk_alert("runtime_silent", "", source="gap", metric="gap_runtime",
              dim_key=f"runtime:{dev}", value=1800.0)
    _mk_alert("task_success_rate_drop", REPO, source="mutation", metric="task_success_rate_mutation",
              value=-0.4)
    data = ev.unified_events(USER, limit=20)
    srcs = data["by_source"]
    assert srcs.get("gap") == 1 and srcs.get("mutation") == 1, srcs
    gap = [x for x in data["events"] if x["source"] == "gap"][0]
    assert gap["next_step"] == ["device", "logs"] and gap["dim_key"] == f"runtime:{dev}"
    assert gap["target"]["device_id"] == str(dev), gap["target"]
    assert gap["state_label_key"] == "observability.state.firing"



def test_user_face_excludes_other_repos_and_platform_and_audit():
    _mk_alert("task_stuck", REPO)
    _mk_alert("task_stuck", OTHER)
    _mk_alert("db_pool_usage", "", level="platform")
    _mk_task("t_ev_other", OTHER, "failed", completed_min_ago=1)
    _mk_change(OTHER, title="ev-test theirs")
    _mk_audit()
    data = ev.unified_events(USER, limit=50)
    repos = {x["repo_key"] for x in data["events"]}
    assert OTHER not in repos, "他人仓库的事件不该出现"
    assert "audit" not in data["by_source"], "审计来源只在管理台"
    assert all(x["source"] != "audit" for x in data["events"])
    assert not [x for x in data["events"] if x["level"] == "platform"], "平台级告警不进用户面"
    assert data["by_source"].get("monitor") == 1, data["by_source"]


def test_global_scope_sees_everything_and_audit():
    _mk_alert("task_stuck", OTHER)
    _mk_alert("db_pool_usage", "", level="platform")
    _mk_audit()
    data = ev.unified_events({"id": 0, "username": "", "org_id": 0}, limit=50,
                             allow_audit=True, global_scope=True)
    srcs = data["by_source"]
    assert srcs.get("audit", 0) >= 1, srcs
    assert data["global"] is True
    assert any(x.get("scope") == "platform" for x in data["events"]), "L2 应能看到平台级事件"
    assert any(x["source"] == "audit" for x in data["events"])



def test_state_repo_and_limit_filters():
    _mk_alert("task_stuck", REPO, status="firing")
    _mk_alert("task_failure_rate", REPO, status="resolved", first_min_ago=30,
              resolved_min_ago=20)
    _mk_alert("task_queue_backlog", OTHER, status="firing")
    only_firing = ev.unified_events(USER, state="firing", limit=20)
    assert all(x["state"] in ("firing", "stuck") for x in only_firing["events"])
    only_resolved = ev.unified_events(USER, state="resolved", limit=20)
    assert only_resolved["by_source"].get("monitor") == 1
    one = ev.unified_events(USER, repo="org/ev-mine", limit=20)
    assert all(x["repo_key"] == REPO for x in one["events"] if x["repo_key"])
    for i in range(5):
        _mk_alert("task_stuck", REPO, dim_key=f"repo:{REPO}#{i}")
    lim = ev.unified_events(USER, limit=3)
    assert len(lim["events"]) == 3 and lim["total"] == 3, "total 是本次返回条数（各来源先各取 limit 再合并截断）"


def test_repo_out_of_scope_raises():
    from src.domains.insight.observability.overview import RepoNotVisible
    with pytest.raises(RepoNotVisible):
        ev.unified_events(USER, repo="org/ev-theirs", limit=10)



def test_failed_task_errors_dict_entries_do_not_500():
    _mk_task("t_ev_d0", REPO, "failed", started_min_ago=20, completed_min_ago=15)
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE agent_tasks SET errors=? WHERE id=?", (
            '[{"error_code":"E_NET","message":"conn refused","localized_message":"网络中断"}]', "t_ev_d0"))
        db.commit()
    for lim in (1, 5, 50):
        data = ev.unified_events(USER, limit=lim)
        assert isinstance(data["events"], list), lim
        failed = [x for x in data["events"] if x["key"] == "task:t_ev_d0:failed"]
        if failed:
            assert isinstance(failed[0]["detail"], str), failed[0]
            assert failed[0]["detail"] in ("conn refused", "网络中断"), failed[0]["detail"]

    from fastapi.testclient import TestClient
    from src.api.deps import require_admin, require_org_member
    from src.api.main import app
    app.dependency_overrides[require_org_member] = lambda: USER
    app.dependency_overrides[require_admin] = lambda: USER
    try:
        with TestClient(app) as cli:
            for lim in (1, 5, 50):
                r = cli.get("/api/obs/events", params={"limit": lim})
                assert r.status_code == 200, (lim, r.text)
            r = cli.get("/api/obs/events", params={"limit": 50, "repo": "org/ev-mine"})
            assert r.status_code == 200, r.text
    finally:
        app.dependency_overrides.pop(require_org_member, None)
        app.dependency_overrides.pop(require_admin, None)


def test_l1_and_l2_routes():
    from fastapi.testclient import TestClient
    from src.api.deps import require_admin, require_org_member
    from src.api.main import app

    _mk_alert("task_stuck", REPO)
    _mk_audit()
    app.dependency_overrides[require_org_member] = lambda: USER
    app.dependency_overrides[require_admin] = lambda: USER
    try:
        with TestClient(app) as cli:
            r = cli.get("/api/obs/events")
            assert r.status_code == 200, r.text
            b = r.json()
            assert b["events"] and b["by_source"].get("monitor", 0) >= 1
            assert all(x["source"] != "audit" for x in b["events"])
            assert cli.get("/api/obs/events", params={"repo": "org/ev-theirs"}).status_code == 404
            r4 = cli.get("/api/obs/events", params={"q": "task_stuck"})
            assert r4.status_code == 200, r4.text
            assert r4.json()["q"] == "task_stuck"
            assert r4.json()["by_source"].get("monitor", 0) >= 1, r4.json()["by_source"]
            assert cli.get("/api/obs/events", params={"q": "zzz-nope"}).json()["events"] == []
            r5 = cli.get("/api/admin/obs/events", params={"q": "%"})
            assert r5.status_code == 200, r5.text
            r2 = cli.get("/api/obs/events", params={"sources": "change"})
            assert r2.status_code == 200 and r2.json()["by_source"].get("monitor") is None
            r3 = cli.get("/api/admin/obs/events")
            assert r3.status_code == 200, r3.text
            assert r3.json()["global"] is True
            assert r3.json()["by_source"].get("audit", 0) >= 1, r3.json()["by_source"]
    finally:
        app.dependency_overrides.pop(require_org_member, None)
        app.dependency_overrides.pop(require_admin, None)



def test_q_searches_the_whole_source_not_just_the_loaded_page():
    _mk_alert("task_stuck", REPO, first_min_ago=10)
    _mk_task("t_ev_stuck", REPO, "running", started_min_ago=30)
    _mk_change(REPO, issue_id="#77", title="ev-test merge keyword-zzz", actor="liufei")

    only_change = ev.unified_events(USER, limit=50, q="keyword-zzz")
    assert [x["source"] for x in only_change["events"]] == ["change"], only_change["events"]
    assert only_change["q"] == "keyword-zzz"

    only_task = ev.unified_events(USER, limit=50, q="T_EV_STUCK")
    assert [x["source"] for x in only_task["events"]] == ["task"], only_task["events"]

    has_alert = ev.unified_events(USER, limit=50, q="task_stuck")
    assert "monitor" in [x["source"] for x in has_alert["events"]], has_alert["events"]

    assert ev.unified_events(USER, limit=50, q="no-such-keyword-xyz")["events"] == []


def test_q_metacharacters_never_break_sql():
    _mk_alert("task_stuck", REPO, first_min_ago=10)
    _mk_change(REPO, title="ev-test merge", actor="liufei")
    for q in ("%", "_", "100%", "a_b", "%' OR '1'='1", "  ev-test  "):
        data = ev.unified_events(USER, limit=50, q=q)
        assert isinstance(data["events"], list), q
        assert data["q"] == q.strip()[:64], (q, data["q"])
    assert len(ev.unified_events(USER, limit=50, q="%")["events"]) >= 2
    assert ev.unified_events(USER, limit=50, q="x" * 200)["q"] == "x" * 64


def test_q_audit_source_is_l2_only():
    _mk_audit()
    assert ev.unified_events(USER, limit=50, q="__test_ev_audit")["events"] == []
    data = ev.unified_events(USER, sources=["audit"], limit=50, allow_audit=True,
                             global_scope=True, q="__test_ev_audit")
    assert [x["source"] for x in data["events"]] == ["audit"], data["events"]



def test_state_full_set_filter():
    _mk_alert("task_stuck", REPO, first_min_ago=10)
    _mk_alert("task_failure_rate", REPO, status="resolved", first_min_ago=40, resolved_min_ago=30)
    _mk_task("t_ev_stuck", REPO, "running", started_min_ago=30)
    _mk_task("t_ev_failed", REPO, "failed", started_min_ago=20, completed_min_ago=15, issue_id="#7")
    _mk_change(REPO, issue_id="#9")

    def srcs(st):
        return sorted({x["source"] for x in ev.unified_events(USER, limit=50, state=st)["events"]})

    assert srcs("failed") == ["task"]
    assert srcs("stuck") == ["task"]
    assert srcs("done") == ["change"]
    assert srcs("firing") == ["monitor", "task"]
    assert srcs("resolved") == ["monitor", "task"]
    assert srcs("cancelled") == []
    assert srcs("") == ["change", "monitor", "task"]
    assert ev.unified_events(USER, limit=50, state="failed")["state"] == "failed"


def test_cursor_pagination_and_truncated_sources():
    for i in range(7):
        _mk_change(REPO, issue_id=f"#{80 + i}", title=f"ev-test merge {i}")

    p1 = ev.unified_events(USER, limit=2)
    assert p1["total"] == 2 and p1["next_cursor"], p1
    assert p1["truncated_sources"] == ["change"], p1["truncated_sources"]
    k1 = [x["key"] for x in p1["events"]]

    p2 = ev.unified_events(USER, limit=2, before=p1["next_cursor"])
    k2 = [x["key"] for x in p2["events"]]
    assert k2 and not (set(k1) & set(k2)), (k1, k2)

    end = ev.unified_events(USER, limit=2, before="2000-01-01T00:00:00+00:00|zzz")
    assert end["events"] == [] and end["next_cursor"] is None
    bad = ev.unified_events(USER, limit=2, before="not-a-cursor")
    assert bad["total"] == 2, bad
    assert ev.parse_cursor("") is None and ev.parse_cursor("a|b") == ("a", "b")


def test_s1_contract_keys_present_on_every_source():
    _mk_alert("task_stuck", REPO, first_min_ago=10)
    _mk_task("t_ev_stuck", REPO, "running", started_min_ago=30)
    _mk_change(REPO, issue_id="#7")
    _mk_audit()
    data = ev.unified_events(USER, limit=50, sources=["monitor", "task", "change"], allow_audit=False)
    need = {"ts_kind", "outcome", "state_label_key", "ended_at", "target", "next_step"}
    for it in data["events"]:
        missing = need - set(it)
        assert not missing, (it["source"], missing)
        assert it["ts_kind"] in ("interval", "point")
        assert isinstance(it["next_step"], list) and it["next_step"], it
        assert set(it["target"]) == {"repo_key", "issue_id", "device_id"}
    au = ev.unified_events(USER, sources=["audit"], limit=10, allow_audit=True,
                           global_scope=True)["events"]
    assert au and au[0]["ts_kind"] == "point" and au[0]["next_step"] == []


def test_issue_5380_task_failed_root_cause_from_failure_info():
    import json
    from src.kernel.session_manager import db, db_lock
    failure_info = json.dumps({
        "error_type": "WorkspaceSetupError", "phase": "workspace",
        "phase_label": "工作区准备阶段",
        "message": "workspace baseline mismatch: issue=#7 reason=diverged",
        "exit_code": -1,
    })
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO events (seq, repo_key, event_type, issue_id, title, status,"
                  " failure_info) VALUES (?,?,?,?,?,?,?)",
                  (900538, REPO, "a2a_event", "#7", "ev-test-5380", "failed", failure_info))
        db.commit()
    _mk_task("t_ev_failed_5380", REPO, "failed", started_min_ago=20,
             completed_min_ago=15, issue_id="#7", event_seq=900538)
    data = ev.unified_events(USER, limit=50)
    failed = [x for x in data["events"]
              if x["source"] == "task" and x["kind"] == "task_failed"][0]
    assert failed["root_cause"] == "workspace"
    assert "pytest failed" in failed["detail"]
