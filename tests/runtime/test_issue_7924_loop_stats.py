import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
os.environ.setdefault("DEVOPS_DB_PATH", str(ROOT / "data" / "test_sessions.db"))

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.kernel.session_manager import db, db_lock

OWNER = "issue7924-owner"
REPO = "repo"
REPO_KEY = f"gitcode:{OWNER}/{REPO}"
FULL = f"{OWNER}/{REPO}"
BASE = f"/api/issues/{OWNER}/{REPO}"


def _clean():
    import src.domains.runtime.routes.issues as ri
    ri._PR_SUB_CACHE.clear()
    with db_lock:
        c = db.cursor()
        for table in ("issue", "events", "managed_repos", "devops_pipeline_scene",
                      "agent_tasks", "event_active_guard"):
            try:
                c.execute(f"DELETE FROM {table} WHERE repo_key=?", (REPO_KEY,))
            except Exception:
                pass
        db.commit()


def _seed_default_scene(scene_id="default-scene"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO managed_repos "
            "(repo_key, repo_owner, repo_name, full_name, dev_scene) VALUES (?,?,?,?,?)",
            (REPO_KEY, OWNER, REPO, FULL, scene_id))
        c.execute(
            "INSERT OR REPLACE INTO devops_pipeline_scene "
            "(scene_id, name, repo_key, nodes_json, is_active) VALUES (?,?,?,?,1)",
            (scene_id, scene_id, REPO_KEY, "[]"))
        db.commit()


def _mk_issue(number, status="active", scene_id="", vcs_exists=1, vcs_checked_at=None):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, status, "
            "scene_id, vcs_exists, vcs_checked_at, stage, owner_agent) "
            "VALUES ('u7924', 'grape_bot', ?, ?, ?, ?, ?, ?, ?, 'coding', 'coding')",
            (REPO_KEY, number, f"issue-{number}", status, scene_id,
             vcs_exists, vcs_checked_at))
        db.commit()


def _mk_pr_event(pr_number, scene_id="scene-a", title=None):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (repo_key, issue_id, event_type, agent_type, title, "
            "summary, status, scene_id) VALUES (?,?,?,?,?,?,?,?)",
            (REPO_KEY, f"#pr_{pr_number}_{scene_id}", "note_hook_pr", "qa",
             title or f"PR {pr_number}", "subscription", "completed", scene_id))
        db.commit()


def _takeover_user(repo_key=REPO_KEY):
    return {"id": "u7924", "auth_type": "takeover", "repo_key": repo_key,
            "agent_type": "coding", "session_key": "takeover:loop-stats"}


def _jwt_user():
    return {"id": "u7924", "auth_type": "jwt"}


def _client(user, monkeypatch=None):
    import src.domains.runtime.routes.issues as ri
    app = FastAPI()
    app.include_router(ri.router)
    app.dependency_overrides[ri.require_org_member] = lambda: user
    return TestClient(app)


def _metric(name, labels=None):
    from src.domains.insight import public as insight_public
    reg = insight_public.prometheus_registry()
    return float(reg.get_sample_value(name, labels or {}) or 0.0)


@pytest.fixture(autouse=True)
def _setup(monkeypatch):
    _clean()
    monkeypatch.setenv("ISSUES_FULL_LIST_MAX_ROWS", "10000")
    yield
    _clean()


def test_loop_stats_http_matches_full_list_and_increments_metrics():
    _seed_default_scene()
    _mk_issue(101, "active", "", vcs_exists=0, vcs_checked_at=None)
    _mk_issue(102, "completed", "")
    _mk_issue(103, "completed", "scene-a")
    _mk_issue(104, "cancelled", "scene-a")
    _mk_issue(105, "failed", "scene-a")
    _mk_issue(106, "active", "scene-a")
    _mk_issue(107, "completed", "scene-b")
    _mk_issue(108, "completed", "scene-b")
    _mk_issue(109, "failed", "scene-b")
    _mk_issue(110, "active", "scene-c")
    _mk_issue(0, "completed", "scene-a")
    _mk_issue("", "completed", "scene-a")
    _mk_issue(111, "completed", "scene-a", vcs_exists=0,
              vcs_checked_at="2026-12-01 00:00:00")
    _mk_issue(112, "completed", "scene-b", vcs_exists=0, vcs_checked_at=None)
    _mk_issue("pr_100_scene-a", "completed", "scene-a")
    _mk_pr_event(100, "scene-a")
    _mk_issue(301, "completed", "scene-half")
    for n in range(302, 309):
        _mk_issue(n, "active", "scene-half")

    ok_before = _metric("grape_runtime_issues_loop_stats_requests_total", {"result": "ok"})
    dur_before = _metric("grape_runtime_issues_loop_stats_duration_seconds_count", {"result": "ok"})
    bytes_before = _metric("grape_runtime_issues_loop_stats_response_bytes_count")

    client = _client(_takeover_user())
    stats_resp = client.get(f"{BASE}/loop-stats")
    assert stats_resp.status_code == 200
    stats = stats_resp.json()
    assert stats["default-scene"] == {"total": 2, "closed": 1, "rate": 50}
    assert stats["scene-a"] == {"total": 4, "closed": 1, "rate": 25}
    assert stats["scene-b"] == {"total": 4, "closed": 3, "rate": 75}
    assert stats["scene-c"] == {"total": 1, "closed": 0, "rate": 0}
    assert stats["scene-half"] == {"total": 8, "closed": 1, "rate": 13}
    assert "" not in stats

    full_resp = _client(_takeover_user() | {"id": "u7924-full"}).get(
        f"{BASE}?per_page=0")
    assert full_resp.status_code == 200
    expected = {}
    for it in full_resp.json()["issues"]:
        if it.get("is_pr_event"):
            continue
        sid = it.get("scene_id")
        if not sid:
            continue
        row = expected.setdefault(sid, {"total": 0, "closed": 0})
        row["total"] += 1
        if it.get("status") == "completed":
            row["closed"] += 1
    assert {sid: (row["total"], row["closed"]) for sid, row in expected.items()} == {
        sid: (row["total"], row["closed"]) for sid, row in stats.items()}

    assert _metric("grape_runtime_issues_loop_stats_requests_total", {"result": "ok"}) >= ok_before + 1
    assert _metric("grape_runtime_issues_loop_stats_duration_seconds_count", {"result": "ok"}) >= dur_before + 1
    assert _metric("grape_runtime_issues_loop_stats_response_bytes_count") >= bytes_before + 1


def test_loop_stats_http_isolation_and_errors(monkeypatch):
    _mk_issue(800, "completed", "")
    no_default = _client(_takeover_user()).get(f"{BASE}/loop-stats")
    assert no_default.status_code == 200
    assert "" not in no_default.json()

    _seed_default_scene()
    _mk_issue(801, "completed", "scene-a")

    assert _client(_takeover_user()).get(f"{BASE}/loop-stats").status_code == 200
    cross = _client(_takeover_user("gitcode:other/repo")).get(f"{BASE}/loop-stats")
    assert cross.status_code == 403

    from src.api import authz_pep, authz_pep_guard, deps
    from src.domains.mgmt import repo_hosting
    monkeypatch.setattr(deps._mgmt_pub, "has_user_repo_relation", lambda uid, rk: False)
    monkeypatch.setattr(deps._mgmt_pub, "repo_readable_by_membership", lambda uid, rk: False)
    monkeypatch.setattr(authz_pep_guard, "resolve_repo_scope", lambda rk: "org:o/repo:r")
    monkeypatch.setattr(repo_hosting, "is_repo_hosted", lambda rk: True)
    monkeypatch.setattr(authz_pep, "mode_for", lambda cap: "enforce")
    monkeypatch.setattr(authz_pep, "check", lambda **kw: {"allow": False, "reason": "NOT_MEMBER"})
    denied = _client(_jwt_user()).get(f"{BASE}/loop-stats")
    assert denied.status_code == 403
    assert denied.json()["detail"]["error_code"] == "PERMISSION_DENIED"

    import src.domains.runtime.routes.issues as ri
    monkeypatch.setattr(ri, "_repo_loop_stats", lambda keys: (_ for _ in ()).throw(RuntimeError("db down")))
    failed = _client(_takeover_user()).get(f"{BASE}/loop-stats")
    assert failed.status_code == 503
    assert failed.json()["detail"]["error_code"] == "LOOP_STATS_UNAVAILABLE"

    monkeypatch.undo()
    _seed_default_scene()
    _mk_issue(803, "completed", "")
    monkeypatch.setattr("src.kernel.bulk_read.reader",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("mgmt down")))
    scene_failed = _client(_takeover_user() | {"id": "u7924-scene"}).get(f"{BASE}/loop-stats")
    assert scene_failed.status_code == 503
    assert scene_failed.json()["detail"]["error_code"] == "LOOP_STATS_UNAVAILABLE"


def test_per_page_zero_guard_http_counts_full_response_and_filters(monkeypatch):
    monkeypatch.setenv("ISSUES_FULL_LIST_MAX_ROWS", "2")
    _mk_issue(401, "active", "scene-a")
    _mk_issue(402, "active", "scene-a")
    _mk_pr_event(500, "scene-a", title="PR 500 review")
    client = _client(_takeover_user())

    blocked_before = _metric("grape_runtime_issues_per_page_zero_requests_total", {"outcome": "blocked"})
    blocked = client.get(f"{BASE}?per_page=0")
    assert blocked.status_code == 400
    detail = blocked.json()["detail"]
    assert detail["error_code"] == "FULL_LIST_TOO_LARGE"
    assert detail["total"] == 3
    assert "per_page" in detail["message"] and "loop-stats" in detail["message"]
    assert _metric("grape_runtime_issues_per_page_zero_requests_total", {"outcome": "blocked"}) >= blocked_before + 1

    monkeypatch.setenv("ISSUES_FULL_LIST_MAX_ROWS", "1")
    filtered = client.get(f"{BASE}?per_page=0&q=issue")
    assert filtered.status_code == 400 and filtered.json()["detail"]["error_code"] == "FULL_LIST_TOO_LARGE"
    by_scene = client.get(f"{BASE}?per_page=0&scene_id=scene-a")
    assert by_scene.status_code == 400 and by_scene.json()["detail"]["error_code"] == "FULL_LIST_TOO_LARGE"

    monkeypatch.setenv("ISSUES_FULL_LIST_MAX_ROWS", "0")
    by_assignee = client.get(f"{BASE}?per_page=0&assignees=nobody")
    assert by_assignee.status_code == 400 and by_assignee.json()["detail"]["error_code"] == "FULL_LIST_TOO_LARGE"

    monkeypatch.setenv("ISSUES_FULL_LIST_MAX_ROWS", "1")
    allowed_before = _metric("grape_runtime_issues_per_page_zero_requests_total", {"outcome": "allowed"})
    status_ok = client.get(f"{BASE}?per_page=0&status=active")
    assert status_ok.status_code == 200
    assert status_ok.json()["total"] == 2
    assert _metric("grape_runtime_issues_per_page_zero_requests_total", {"outcome": "allowed"}) >= allowed_before + 1

    monkeypatch.setenv("ISSUES_FULL_LIST_MAX_ROWS", "10000")
    repeated_before = _metric("grape_runtime_issues_per_page_zero_requests_total", {"outcome": "allowed"})
    first_ok = client.get(f"{BASE}?per_page=0")
    assert first_ok.status_code == 200
    after_first = _metric("grape_runtime_issues_per_page_zero_requests_total", {"outcome": "allowed"})
    assert after_first >= repeated_before + 1
    second_ok = client.get(f"{BASE}?per_page=0")
    assert second_ok.status_code == 200
    assert _metric("grape_runtime_issues_per_page_zero_requests_total", {"outcome": "allowed"}) >= after_first + 1

    monkeypatch.setenv("ISSUES_FULL_LIST_MAX_ROWS", "1")
    after_threshold_change = client.get(f"{BASE}?per_page=0")
    assert after_threshold_change.status_code == 400
    assert after_threshold_change.json()["detail"]["error_code"] == "FULL_LIST_TOO_LARGE"

    monkeypatch.setenv("ISSUES_FULL_LIST_MAX_ROWS", "2")
    pr_by_title = client.get(f"{BASE}", params={"per_page": "0", "q": "PR 500"})
    assert pr_by_title.status_code == 200
    assert [it["issue_number"] for it in pr_by_title.json()["issues"]] == [500]
    monkeypatch.setenv("ISSUES_FULL_LIST_MAX_ROWS", "0")
    pr_over_limit = client.get(f"{BASE}", params={"per_page": "0", "q": "PR 500"})
    assert pr_over_limit.status_code == 400
    assert pr_over_limit.json()["detail"]["total"] == 1


def test_per_page_zero_guard_http_fail_closed_paths(monkeypatch):
    monkeypatch.setenv("ISSUES_FULL_LIST_MAX_ROWS", "2")
    for n in range(1, 4):
        _mk_issue(n, "completed", "scene-a")
    client = _client(_takeover_user())

    error_before = _metric("grape_runtime_issues_per_page_zero_requests_total", {"outcome": "error"})
    import src.domains.runtime.routes.issues as ri
    orig_count = ri._count_issues
    monkeypatch.setattr(ri, "_count_issues", lambda *a, **k: None)
    failed = client.get(f"{BASE}?per_page=0")
    assert failed.status_code == 503
    assert failed.json()["detail"]["error_code"] == "FULL_LIST_GUARD_UNAVAILABLE"
    assert _metric("grape_runtime_issues_per_page_zero_requests_total", {"outcome": "error"}) >= error_before + 1

    monkeypatch.setattr(ri, "_count_issues", orig_count)
    monkeypatch.setenv("ISSUES_FULL_LIST_MAX_ROWS", "5")
    monkeypatch.setattr(ri, "_count_pr_subscription_cards", lambda *a, **k: None)
    pr_failed = client.get(f"{BASE}?per_page=0&q=issue")
    assert pr_failed.status_code == 503
    assert pr_failed.json()["detail"]["error_code"] == "FULL_LIST_GUARD_UNAVAILABLE"

    monkeypatch.setattr(ri, "_count_pr_subscription_cards", lambda *a, **k: 0)
    monkeypatch.setenv("ISSUES_DEFAULT_PER_PAGE", "0")
    monkeypatch.setenv("ISSUES_FULL_LIST_MAX_ROWS", "2")
    default_zero = client.get(f"{BASE}")
    assert default_zero.status_code == 400
    assert default_zero.json()["detail"]["error_code"] == "FULL_LIST_TOO_LARGE"


def test_loop_stats_route_registered_before_detail_and_dashboard_uses_it():
    from fastapi.routing import APIRoute
    from src.domains.runtime.routes import issues as ri
    routes = [r for r in ri.router.routes if isinstance(r, APIRoute)]
    stats_idx = next(i for i, r in enumerate(routes)
                     if r.path == "/api/issues/{owner}/{repo}/loop-stats")
    detail_idx = next(i for i, r in enumerate(routes) if r.operation_id == "issues_detail")
    assert stats_idx < detail_idx

    vue = (ROOT / "src/api/frontend/app/src/views/DashboardView.vue").read_text(encoding="utf-8")
    assert "?per_page=0" not in vue
    assert "/loop-stats" in vue


def test_per_page_zero_scene_filter_counts_matching_pr_cards(monkeypatch):
    monkeypatch.setenv("ISSUES_FULL_LIST_MAX_ROWS", "1")
    _seed_default_scene()
    _mk_issue(601, "active", "scene-a")
    _mk_pr_event(700, "scene-a", title="PR 700 review")
    _mk_pr_event(701, "scene-b", title="PR 701 review")
    client = _client(_takeover_user())
    blocked = client.get(f"{BASE}?per_page=0&scene_id=scene-a")
    assert blocked.status_code == 400
    assert blocked.json()["detail"]["total"] == 2
