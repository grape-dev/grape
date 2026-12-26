import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

REPO = "gitcode:org/repo"
REPO_OTHER = "gitcode:other/repo2"
BOT = "grape_bot"


def _db():
    from src.kernel.session_manager import db
    return db


def _exec(sql, params=()):
    from src.kernel.session_manager import db_lock
    with db_lock:
        c = _db().cursor()
        c.execute(sql, tuple(params))
        _db().commit()
        return c


def _cleanup():
    _exec("DELETE FROM issue WHERE repo_key IN (?,?)", (REPO, REPO_OTHER))
    _exec(
        "DELETE FROM obs_llm_usage WHERE repo_key IN (?,?)", (REPO, REPO_OTHER))
    _exec("DELETE FROM agent_tasks WHERE repo_key IN (?,?)", (REPO, REPO_OTHER))


@pytest.fixture(autouse=True)
def _clean_board_tables():
    _cleanup()
    _grant_repo_access()
    yield
    _cleanup()


def _seed_issue(repo_key, number, creator="", assignee="", status="active",
                is_subtask=0):
    _exec(
        "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title,"
        " status, is_subtask_mode, created_by) VALUES (0,?,?,?,'t',?,?,?)",
        (assignee, repo_key, number, status, is_subtask, creator))


def _grant_repo_access(user_id=122901):
    from src.domains.mgmt.user import db as user_db
    for rk, base in (("gitcode:org/repo", ("org", "repo")),
                     ("gitcode:other/repo2", ("other", "repo2"))):
        _exec("DELETE FROM managed_repos WHERE repo_key=?", (rk,))
        user_db.add_managed_repo(rk, base[0], base[1])
        _exec("DELETE FROM user_repos WHERE user_id=? AND repo_key=?",
              (user_id, rk))
        user_db.mark_user_repo_join(user_id, rk)


def _seed_task_task_usage(task_id, repo_key, issue_number, usage,
                          run_kind="task"):
    _exec(
        "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, prompt,"
        " repo_key, agent_type, issue_id, status) VALUES"
        " (?,'sess',7,'p',?,'coding',?,'completed')",
        (task_id, repo_key, f"#{issue_number}"))
    lu = __import__(
        "src.domains.insight.observability.llm_usage", fromlist=["record_usage"]).record_usage
    lu(task_id, [usage], source="hermes")


def _client():
    from fastapi.testclient import TestClient
    from src.api.deps import require_org_member
    from src.api.main import app

    user = {"id": 122901, "username": "board-user", "org_id": 0,
            "org_role": "owner"}
    app.dependency_overrides[require_org_member] = lambda: user
    return TestClient(app), app, require_org_member



def test_t1_endpoint_registered_not_404():
    cli, app, _dep = _client()
    try:
        r = cli.get("/api/dashboard/efficiency", params={"repo": "org/repo"})
        assert r.status_code != 404, \
            f"endpoint not registered: {r.status_code} {r.text[:200]}"
    finally:
        app.dependency_overrides.pop(_dep, None)


def test_t2_empty_data_returns_empty_contributors():
    cli, app, _dep = _client()
    try:
        r = cli.get("/api/dashboard/efficiency", params={"repo": "org/repo"})
        assert r.status_code == 200, r.text[:300]
        body = r.json()
        assert body.get("contributors") == []
        assert body.get("total_issues") == 0
        assert body.get("completed_issues") == 0
        assert body.get("total_tokens") == 0
        assert body.get("repo") == REPO
    finally:
        app.dependency_overrides.pop(_dep, None)



def test_t3_issue_counts_per_creator_with_assignee_fallback():
    _seed_issue(REPO, 101, creator="alice")
    _seed_issue(REPO, 102, creator="alice", status="completed")
    _seed_issue(REPO, 103, creator="", assignee="bob")
    _seed_issue(REPO, 104, creator="bob", status="completed")
    _seed_issue(REPO, 105, creator="bob", status="completed")
    cli, app, _dep = _client()
    try:
        body = cli.get("/api/dashboard/efficiency",
                       params={"repo": "org/repo"}).json()
        by = {c["user"]: c for c in body["contributors"]}
        assert by["alice"]["issues"] == 2 and by["alice"]["completed"] == 1
        assert by["bob"]["issues"] == 3 and by["bob"]["completed"] == 2
        assert body["total_issues"] == 5 and body["completed_issues"] == 3
    finally:
        app.dependency_overrides.pop(_dep, None)


def test_t4_sorted_by_issues_desc_and_limit():
    _seed_issue(REPO, 201, creator="alice")
    for i in range(3):
        _seed_issue(REPO, 202 + i, creator="bob")
    _seed_issue(REPO, 205, creator="carol")
    cli, app, _dep = _client()
    try:
        body = cli.get("/api/dashboard/efficiency",
                       params={"repo": "org/repo", "limit": 2}).json()
        users = [c["user"] for c in body["contributors"]]
        assert users == ["bob", "alice"], users
    finally:
        app.dependency_overrides.pop(_dep, None)



def test_t5_tokens_attributed_via_task_issue_creator_chain():
    _seed_issue(REPO, 301, creator="alice")
    _seed_task_task_usage("t_1229_a1", REPO, 301,
                          {"model": "glm-5.3", "input": 60, "output": 10,
                           "turn": 0})
    _seed_task_task_usage("t_1229_a2", REPO, 301,
                          {"model": "glm-5.3", "input": 40, "output": 10,
                           "cache_read": 10, "cache_write": 5, "reasoning": 999,
                           "turn": 1})
    cli, app, _dep = _client()
    try:
        body = cli.get("/api/dashboard/efficiency",
                       params={"repo": "org/repo"}).json()
        by = {c["user"]: c for c in body["contributors"]}
        assert by["alice"]["total_tokens"] == 135, by.get("alice")
        assert by["alice"]["input_tokens"] == 100
        assert by["alice"]["output_tokens"] == 20
        assert body["total_tokens"] == 135
    finally:
        app.dependency_overrides.pop(_dep, None)


def test_t5b_orphan_task_usage_dropped():
    _seed_issue(REPO, 302, creator="alice")
    _seed_task_task_usage("t_1229_orphan", REPO, 999,
                          {"model": "glm-5.3", "input": 50, "output": 5,
                           "turn": 0})
    cli, app, _dep = _client()
    try:
        body = cli.get("/api/dashboard/efficiency",
                       params={"repo": "org/repo"}).json()
        by = {c["user"]: c for c in body["contributors"]}
        assert by["alice"]["total_tokens"] == 0
        assert body["total_tokens"] == 0
    finally:
        app.dependency_overrides.pop(_dep, None)



def test_t6_bot_and_subtasks_excluded():
    from unittest.mock import patch
    _seed_issue(REPO, 401, creator=BOT)
    _seed_issue(REPO, 402, creator="alice", is_subtask=1)
    _seed_issue(REPO, 403, creator="alice")
    with patch("src.domains.mgmt.user.db.get_all_bot_usernames", return_value=[BOT]):
        cli, app, _dep = _client()
        try:
            body = cli.get("/api/dashboard/efficiency",
                           params={"repo": "org/repo"}).json()
        finally:
            app.dependency_overrides.pop(_dep, None)
    users = [c["user"] for c in body["contributors"]]
    assert users == ["alice"], users
    assert body["total_issues"] == 1


def test_t6b_bot_issue_tokens_dropped():
    from unittest.mock import patch
    _seed_issue(REPO, 404, creator=BOT)
    _seed_task_task_usage("t_1229_bot", REPO, 404,
                          {"model": "glm-5.3", "input": 80, "output": 8,
                           "turn": 0})
    with patch("src.domains.mgmt.user.db.get_all_bot_usernames", return_value=[BOT]):
        cli, app, _dep = _client()
        try:
            body = cli.get("/api/dashboard/efficiency",
                           params={"repo": "org/repo"}).json()
        finally:
            app.dependency_overrides.pop(_dep, None)
    assert body["contributors"] == []
    assert body["total_tokens"] == 0


def test_t7_missing_repo_param_returns_empty():
    _seed_issue(REPO, 405, creator="alice")
    cli, app, _dep = _client()
    try:
        body = cli.get("/api/dashboard/efficiency").json()
        assert body["contributors"] == [] and body["repo"] == ""
    finally:
        app.dependency_overrides.pop(_dep, None)


def test_t8_anonymous_request_401():
    from fastapi.testclient import TestClient
    from src.api.main import app
    with TestClient(app) as anon_cli:
        r = anon_cli.get("/api/dashboard/efficiency",
                         params={"repo": "org/repo"})
        assert r.status_code == 401, r.text[:200]


def test_t9_repo_isolation():
    _seed_issue(REPO, 501, creator="alice")
    _seed_issue(REPO_OTHER, 502, creator="mallory")
    _seed_task_task_usage("t_1229_iso", REPO_OTHER, 502,
                          {"model": "glm-5.3", "input": 70, "output": 7,
                           "turn": 0})
    cli, app, _dep = _client()
    try:
        body = cli.get("/api/dashboard/efficiency",
                       params={"repo": "org/repo"}).json()
        users = [c["user"] for c in body["contributors"]]
        assert "mallory" not in users
        assert body["total_issues"] == 1 and body["total_tokens"] == 0
    finally:
        app.dependency_overrides.pop(_dep, None)


def test_t9b_no_platform_prefix_accepted():
    _seed_issue(REPO, 503, creator="alice")
    cli, app, _dep = _client()
    try:
        body = cli.get("/api/dashboard/efficiency",
                       params={"repo": "org/repo"}).json()
        assert body["total_issues"] == 1
        assert body["repo"] == REPO
    finally:
        app.dependency_overrides.pop(_dep, None)
