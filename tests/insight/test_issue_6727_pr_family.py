import json
import os
import sys
import time

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, ROOT)

import pytest

from src.kernel.session_manager import db, db_lock

RK = "gitcode:org/prfam6727"
UID = 672701
USER = {"id": UID, "username": "prfam6727-obs", "org_id": 0, "org_role": "owner"}

NOW = time.time()
AGE_3451 = 4.5 * 24
AGE_3157 = 6.1 * 24
AGE_3450 = 4.5 * 24
AGE_3612 = 2.9 * 24
AGE_3621 = 2.7 * 24
AGE_FRESH = 1.0


def _iso(hours_ago: float) -> str:
    from datetime import datetime, timezone
    return datetime.fromtimestamp(NOW - hours_ago * 3600, tz=timezone.utc).isoformat()


def _purge():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key=?", (RK,))
        c.execute("DELETE FROM obs_alert_events WHERE repo_key=?", (RK,))
        c.execute("DELETE FROM user_repos WHERE user_id=? AND repo_key=?", (UID, RK))
        db.commit()


@pytest.fixture(autouse=True)
def _clean():
    _purge()
    with db_lock:
        c = db.cursor()
        c.execute("INSERT OR REPLACE INTO user_repos (user_id, repo_key, owner, name, is_admin, is_join)"
                   " VALUES (?, ?, 'org', 'prfam6727', 1, 1)", (UID, RK))
        db.commit()
    yield
    _purge()


def _insert(pr, event_type, payload, created_at, issue_id):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (repo_key, issue_id, event_type, payload, created_at) "
            "VALUES (?,?,?,?,?)",
            (RK, issue_id, event_type, json.dumps(payload), created_at))
        db.commit()


def _family():
    _insert(3451, "pull_request_opened", {
        "pr_number": 3451,
        "base": {"ref": "dev"}, "head": {"ref": "dev-ljt"},
        "mergeable": False, "approval_reviewers": [],
        "mergeable_state": {"approval_reviewers_required_passed": False},
    }, _iso(AGE_3451), "#3399")
    _insert(3157, "pull_request_opened", {
        "pr_number": 3157,
        "base": {"ref": "dev-ljt"}, "head": {"ref": "feat/issue-6213"},
        "mergeable": False, "approval_reviewers": [],
        "mergeable_state": {"approval_reviewers_required_passed": False},
    }, _iso(AGE_3157), "#3157")
    _insert(3450, "pull_request_opened", {
        "pr_number": 3450,
        "base": {"ref": "dev-ljt"}, "head": {"ref": "feat/issue-6448"},
        "mergeable": False, "approval_reviewers": [],
        "mergeable_state": {"approval_reviewers_required_passed": False},
    }, _iso(AGE_3450), "#3450")
    _insert(3612, "pull_request_opened", {
        "pull_request": {
            "number": 3612,
            "base": {"ref": "dev-ljt"}, "head": {"ref": "feat/issue-6610"},
            "mergeable": True, "approval_reviewers": [],
            "mergeable_state": {"approval_reviewers_required_passed": False},
        }}, _iso(AGE_3612), "#3612")
    _insert(3621, "pull_request_opened", {
        "pr_number": 3621,
        "base": {"ref": "dev-ljt"}, "head": {"ref": "feat/issue-6619"},
        "mergeable": True, "approval_reviewers": [],
        "mergeable_state": {"approval_reviewers_required_passed": False},
    }, _iso(AGE_3621), "#3621")
    _insert(3500, "pull_request_merged", {
        "pr_number": 3500, "base": {"ref": "dev"}, "head": {"ref": "feat/issue-old"},
        "mergeable": True, "approval_reviewers": ["reviewer1"],
        "mergeable_state": {"approval_reviewers_required_passed": True},
    }, _iso(AGE_3612), "#3500")
    _insert(3700, "pull_request_opened", {
        "pr_number": 3700,
        "base": {"ref": "dev"}, "head": {"ref": "feat/issue-new"},
        "mergeable": True, "approval_reviewers": ["reviewer1"],
        "mergeable_state": {"approval_reviewers_required_passed": True},
    }, _iso(AGE_FRESH), "#3700")


def _patrol():
    from src.domains.insight.observability import pr_family
    return pr_family.patrol(USER)


def test_patrol_hits_family_and_columns():
    _family()
    out = _patrol()
    rows = out["rows"]
    assert [r["pr"] for r in rows] == [3451, 3157, 3450, 3612, 3621, 3700], rows
    assert list(rows[0].keys())[:8] == out["columns"]
    assert out["columns"] == ["issue", "pr", "base", "head", "age",
                              "blocking_codes", "parent_pr", "needs_action_by"]
    p = rows[0]
    assert (p["base"], p["head"], p["issue"]) == ("dev", "dev-ljt", "#3399")
    assert set(p["blocking_codes"]) == {
        "reviewers_not_assigned", "approval_reviewers_required_passed",
        "conflict_passed", "age_over_threshold"}
    assert p["parent_pr"] == "" and p["needs_action_by"] == "author"
    assert round(p["age"]) == round(AGE_3451)


def test_children_annotated_blocked_on_parent():
    _family()
    out = _patrol()
    children = [r for r in out["rows"] if r["pr"] in (3157, 3450, 3612, 3621)]
    assert len(children) == 4
    for r in children:
        assert r["parent_pr"] == 3451
        assert r["base"] == "dev-ljt"
    r3612 = next(r for r in children if r["pr"] == 3612)
    assert "conflict_passed" not in r3612["blocking_codes"]
    assert "reviewers_not_assigned" in r3612["blocking_codes"]
    assert r3612["needs_action_by"] == "maintainer"


def test_promotion_singled_out_and_single_escalation_alert():
    _family()
    out = _patrol()
    assert [p["pr"] for p in out["promotions"]] == [3451]
    alerts = out["alerts"]
    assert len(alerts) == 1, alerts
    a = alerts[0]
    assert a["kind"] == "escalate" and a["pr"] == 3451
    assert (a["base"], a["head"]) == ("dev", "dev-ljt")
    assert a["blocked_children"] == [3157, 3450, 3612, 3621]
    assert "conflict_passed" in a["blocking_codes"]
    assert a["needs_action_by"] == "author"


def test_idempotent_rerun_and_no_write_side_effect():
    _family()
    with db_lock:
        events_before = db.cursor().execute(
            "SELECT COUNT(*) FROM events WHERE repo_key=?", (RK,)).fetchone()[0]
        obs_before = db.cursor().execute(
            "SELECT COUNT(*) FROM obs_alert_events WHERE repo_key=?", (RK,)).fetchone()[0]
    first = _patrol()
    second = _patrol()
    assert first["rows"] == second["rows"]
    assert first["promotions"] == second["promotions"]
    assert first["alerts"] == second["alerts"]
    with db_lock:
        events_after = db.cursor().execute(
            "SELECT COUNT(*) FROM events WHERE repo_key=?", (RK,)).fetchone()[0]
        obs_after = db.cursor().execute(
            "SELECT COUNT(*) FROM obs_alert_events WHERE repo_key=?", (RK,)).fetchone()[0]
    assert events_after == events_before
    assert obs_after == obs_before == 0


def test_recurrence_check_backfills_existing_issue():
    _family()
    from src.domains.insight.observability import pr_family
    hit = pr_family.recurrence_check(USER, issue="#3157")
    assert hit["create_new"] is False
    assert hit["existing_issue"] == "#3157"
    assert hit["in_flight_prs"] == [3157]
    miss = pr_family.recurrence_check(USER, issue="#9999")
    assert miss["create_new"] is True
    assert miss["in_flight_prs"] == []


def test_routes_end_to_end():
    from src.api.deps import require_admin, require_org_member
    from src.api.main import app
    from fastapi.testclient import TestClient
    _family()
    app.dependency_overrides[require_org_member] = lambda: USER
    app.dependency_overrides[require_admin] = lambda: USER
    try:
        with TestClient(app) as cli:
            r = cli.get("/api/obs/pr-family")
            assert r.status_code == 200, r.text
            b = r.json()
            assert [x["pr"] for x in b["promotions"]] == [3451]
            assert len(b["alerts"]) == 1 and b["alerts"][0]["pr"] == 3451
            rr = cli.get("/api/obs/pr-family/recurrence",
                         params={"repo": "org/prfam6727", "issue": "#3621"})
            assert rr.status_code == 200, rr.text
            rb = rr.json()
            assert rb["create_new"] is False
            assert rb["in_flight_prs"] == [3621]
            r404 = cli.get("/api/obs/pr-family", params={"repo": "org/other"})
            assert r404.status_code == 404
    finally:
        app.dependency_overrides.pop(require_org_member, None)
        app.dependency_overrides.pop(require_admin, None)


def test_standalone_pr_without_exit_alerts_individually():
    _insert(3800, "pull_request_opened", {
        "pr_number": 3800,
        "base": {"ref": "weekly-999"}, "head": {"ref": "feat/issue-3800"},
        "mergeable": False, "approval_reviewers": [],
        "mergeable_state": {"approval_reviewers_required_passed": False},
    }, _iso(30 * 24), "#3800")
    out = _patrol()
    alerts = out["alerts"]
    assert [a["pr"] for a in alerts] == [3800]
    assert alerts[0]["kind"] == "pr_blocked"
    row = next(r for r in out["rows"] if r["pr"] == 3800)
    assert row["parent_pr"] == ""


def test_long_stuck_pr_keeps_full_age_and_recurrence():
    from src.domains.insight.observability import pr_family
    _insert(3820, "pull_request_opened", {
        "pr_number": 3820,
        "base": {"ref": "dev"}, "head": {"ref": "feat/issue-3820"},
        "mergeable": False, "approval_reviewers": [],
        "mergeable_state": {"approval_reviewers_required_passed": False},
    }, _iso(200 * 24), "#3820")
    out = _patrol()
    row = next(r for r in out["rows"] if r["pr"] == 3820)
    assert round(row["age"]) == round(200 * 24)
    assert "age_over_threshold" in row["blocking_codes"]
    hit = pr_family.recurrence_check(USER, issue="#3820")
    assert hit["create_new"] is False
    assert hit["in_flight_prs"] == [3820]


def test_scan_failure_surfaces_instead_of_empty_table(monkeypatch):
    from fastapi.testclient import TestClient
    from src.api.deps import require_admin, require_org_member
    from src.api.main import app
    from src.domains.insight.observability import pr_family
    from src.domains.runtime import public as runtime_public

    def _boom(*_a, **_k):
        raise RuntimeError("runtime db unavailable")

    monkeypatch.setattr(runtime_public, "pr_lifecycle_rows_any", _boom)
    with pytest.raises(RuntimeError):
        pr_family.patrol(USER)
    app.dependency_overrides[require_org_member] = lambda: USER
    app.dependency_overrides[require_admin] = lambda: USER
    try:
        with TestClient(app) as cli:
            assert cli.get("/api/obs/pr-family").status_code == 500
    finally:
        app.dependency_overrides.pop(require_org_member, None)
        app.dependency_overrides.pop(require_admin, None)


def test_lifecycle_scan_keeps_global_newest_across_chunks(monkeypatch):
    from src.domains.runtime import public as runtime_public
    RK2 = "gitcode:org/prfam6727-second"
    monkeypatch.setattr(runtime_public, "_PR_LIFECYCLE_KEY_CHUNK", 1)
    _insert(3901, "pull_request_opened", {"pr_number": 3901}, _iso(5), "#3901")
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO events (repo_key, issue_id, event_type, payload, created_at)"
                  " VALUES (?,?,?,?,?)",
                  (RK2, "#3902", "pull_request_opened", json.dumps({"pr_number": 3902}), _iso(4)))
        db.commit()
    _insert(3903, "pull_request_opened", {"pr_number": 3903}, _iso(3), "#3903")
    try:
        rows = runtime_public.pr_lifecycle_rows_any([RK, RK2], limit=2)
        assert [(r[0], len(r)) for r in rows] == [(RK, 5), (RK2, 5)]
        assert [json.loads(r[3])["pr_number"] for r in rows] == [3903, 3902]
    finally:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM events WHERE repo_key=?", (RK2,))
            db.commit()


def test_promotion_requires_dev_base():
    _insert(3990, "pull_request_opened", {
        "pr_number": 3990, "base": {"ref": "feat/stack"}, "head": {"ref": "feat/leaf"},
        "mergeable": True, "approval_reviewers": ["r1"],
        "mergeable_state": {"approval_reviewers_required_passed": True},
    }, _iso(AGE_3451), "#3990")
    _insert(3991, "pull_request_opened", {
        "pr_number": 3991, "base": {"ref": "feat/leaf"}, "head": {"ref": "feat/leaf-2"},
        "mergeable": True, "approval_reviewers": ["r1"],
        "mergeable_state": {"approval_reviewers_required_passed": True},
    }, _iso(AGE_3621), "#3991")
    _insert(3992, "pull_request_opened", {
        "pr_number": 3992, "base": {"ref": "dev"}, "head": {"ref": "dev-ljt"},
        "mergeable": True, "approval_reviewers": ["r1"],
        "mergeable_state": {"approval_reviewers_required_passed": True},
    }, _iso(AGE_3621), "#3992")
    out = _patrol()
    assert [p["pr"] for p in out["promotions"]] == [3992]
    row3991 = next(r for r in out["rows"] if r["pr"] == 3991)
    assert row3991["parent_pr"] == 3990
