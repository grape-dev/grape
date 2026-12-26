import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

REPO = "gitcode:org/repo"
UNASSIGNED = "(未归属)"

_UID_BASE = 133700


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
    _exec("DELETE FROM issue WHERE repo_key=?", (REPO,))
    _exec("DELETE FROM obs_llm_usage WHERE repo_key=?", (REPO,))
    _exec("DELETE FROM agent_tasks WHERE repo_key=?", (REPO,))
    _exec("DELETE FROM unified_user_mapping WHERE user_id>? AND user_id<=?",
          (_UID_BASE, _UID_BASE + 50))


@pytest.fixture(autouse=True)
def _clean_tables():
    _cleanup()
    _grant_repo_access()
    yield
    _cleanup()


def _seed_issue(repo_key, number, creator="", assignee="", user_id=0,
                status="active", is_subtask=0, user_id_null=False):
    if user_id_null:
        _exec(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title,"
            " status, is_subtask_mode, created_by) VALUES (NULL,?,?,?,'t',?,?,?)",
            (assignee, repo_key, number, status, is_subtask, creator))
        return
    _exec(
        "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title,"
        " status, is_subtask_mode, created_by) VALUES (?,?,?,?,'t',?,?,?)",
        (user_id, assignee, repo_key, number, status, is_subtask, creator))


def _seed_mapping(user_id, gitcode_user="", github_login=""):
    _exec(
        "INSERT INTO unified_user_mapping (user_id, gitcode_user, github_login)"
        " VALUES (?,?,?)", (user_id, gitcode_user, github_login))


def _seed_account(user_id, username):
    _exec(
        "INSERT OR REPLACE INTO grape_accounts (id, username) VALUES (?,?)",
        (str(user_id), username))


def _grant_repo_access(user_id=133701):
    from src.domains.mgmt.user import db as user_db
    base = ("org", "repo")
    _exec("DELETE FROM managed_repos WHERE repo_key=?", (REPO,))
    user_db.add_managed_repo(REPO, base[0], base[1])
    _exec("DELETE FROM user_repos WHERE user_id=? AND repo_key=?", (user_id, REPO))
    user_db.mark_user_repo_join(user_id, REPO)


def _client():
    from fastapi.testclient import TestClient
    from src.api.deps import require_org_member
    from src.api.main import app

    user = {"id": 133701, "username": "board-user", "org_id": 0,
            "org_role": "owner"}
    app.dependency_overrides[require_org_member] = lambda: user
    return TestClient(app), app, require_org_member



def test_user_id_fallback_via_gitcode_mapping():
    _seed_account(_UID_BASE + 1, "carol")
    _seed_issue(REPO, 601, user_id=_UID_BASE + 1)
    _seed_issue(REPO, 602, user_id=_UID_BASE + 1, status="completed")
    cli, app, _dep = _client()
    try:
        body = cli.get("/api/dashboard/efficiency",
                       params={"repo": "org/repo"}).json()
        by = {c["user"]: c for c in body["contributors"]}
        assert by["carol"]["issues"] == 2 and by["carol"]["completed"] == 1
        assert body["total_issues"] == 2
    finally:
        app.dependency_overrides.pop(_dep, None)


def test_user_id_fallback_github_login_when_no_gitcode():
    _seed_account(_UID_BASE + 2, "carol-gh")
    _seed_issue(REPO, 603, user_id=_UID_BASE + 2)
    cli, app, _dep = _client()
    try:
        body = cli.get("/api/dashboard/efficiency",
                       params={"repo": "org/repo"}).json()
        by = {c["user"]: c for c in body["contributors"]}
        assert by["carol-gh"]["issues"] == 1
    finally:
        app.dependency_overrides.pop(_dep, None)



def test_unassigned_bucket_counts_double_empty_rows():
    _seed_issue(REPO, 611, creator="alice")
    _seed_issue(REPO, 612)
    _seed_issue(REPO, 613, user_id=_UID_BASE + 3)
    cli, app, _dep = _client()
    try:
        body = cli.get("/api/dashboard/efficiency",
                       params={"repo": "org/repo"}).json()
        by = {c["user"]: c for c in body["contributors"]}
        assert by[UNASSIGNED]["issues"] == 2
        assert body["total_issues"] == 3
    finally:
        app.dependency_overrides.pop(_dep, None)


def test_unassigned_tokens_attributed_to_bucket():
    _seed_issue(REPO, 614)
    _exec(
        "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, prompt,"
        " repo_key, agent_type, issue_id, status) VALUES"
        " ('t_1337_u','sess',7,'p',?,'coding','#614','completed')", (REPO,))
    lu = __import__(
        "src.domains.insight.observability.llm_usage", fromlist=["record_usage"]).record_usage
    lu("t_1337_u", [{"model": "glm-5.3", "input": 30, "output": 3, "turn": 0}],
       source="hermes")
    cli, app, _dep = _client()
    try:
        body = cli.get("/api/dashboard/efficiency",
                       params={"repo": "org/repo"}).json()
        by = {c["user"]: c for c in body["contributors"]}
        assert by[UNASSIGNED]["total_tokens"] == 33
        assert body["total_tokens"] == 33
    finally:
        app.dependency_overrides.pop(_dep, None)



def test_bot_rule_covers_list_missing_bots():
    _seed_issue(REPO, 621, creator="grace_bot")
    _seed_issue(REPO, 622, creator="grape_dev_bot")
    _seed_issue(REPO, 623, creator="Foo-Bot")
    _seed_issue(REPO, 624, creator="alice")
    cli, app, _dep = _client()
    try:
        body = cli.get("/api/dashboard/efficiency",
                       params={"repo": "org/repo"}).json()
        users = [c["user"] for c in body["contributors"]]
        assert users == ["alice"], users
        assert body["total_issues"] == 1
    finally:
        app.dependency_overrides.pop(_dep, None)


def test_bot_rule_in_token_chain():
    _seed_issue(REPO, 625, creator="grace_bot")
    _exec(
        "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, prompt,"
        " repo_key, agent_type, issue_id, status) VALUES"
        " ('t_1337_bot','sess',7,'p',?,'coding','#625','completed')", (REPO,))
    lu = __import__(
        "src.domains.insight.observability.llm_usage", fromlist=["record_usage"]).record_usage
    lu("t_1337_bot",
       [{"model": "glm-5.3", "input": 80, "output": 8, "turn": 0}],
       source="hermes")
    cli, app, _dep = _client()
    try:
        body = cli.get("/api/dashboard/efficiency",
                       params={"repo": "org/repo"}).json()
        assert body["total_tokens"] == 0
        assert body["contributors"] == []
    finally:
        app.dependency_overrides.pop(_dep, None)


@pytest.fixture
def _issue_user_id_nullable():
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        cols = [r[1] for r in c.execute("PRAGMA table_info(issue)").fetchall()]
        _ddl_row = c.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='issue'"
        ).fetchone()
        _ix_rows = c.execute(
            "SELECT sql FROM sqlite_master WHERE type='index'"
            " AND tbl_name='issue' AND sql IS NOT NULL").fetchall()
        assert _ddl_row, "issue 表必须已初始化"
        orig_ddl, orig_indexes = _ddl_row[0], [r[0] for r in _ix_rows]
        nullable_ddl = orig_ddl.replace(
            "user_id          INTEGER NOT NULL", "user_id          INTEGER")
        if nullable_ddl == orig_ddl:
            nullable_ddl = orig_ddl.replace(
                "user_id          VARCHAR(36) NOT NULL", "user_id          VARCHAR(36)")
        assert nullable_ddl != orig_ddl, "user_id NOT NULL 放宽未生效（DDL 文案漂移？）"
        c.execute("DROP TABLE IF EXISTS issue_nullable_1337")
        c.execute(nullable_ddl.replace("issue (", "issue_nullable_1337 (", 1))
        c.execute(f"INSERT INTO issue_nullable_1337 ({','.join(cols)})"
                  f" SELECT {','.join(cols)} FROM issue")
        c.execute("DROP TABLE issue")
        c.execute("ALTER TABLE issue_nullable_1337 RENAME TO issue")
        db.commit()
    yield
    with db_lock:
        c = db.cursor()
        sel = ",".join("COALESCE(user_id,0)" if x == "user_id" else x
                       for x in cols)
        c.execute("DROP TABLE IF EXISTS issue")
        c.execute(orig_ddl)
        for ix in orig_indexes:
            c.execute(ix)
        c.execute(f"INSERT INTO issue ({','.join(cols)}) SELECT {sel}"
                  " FROM issue")
        db.commit()


def test_issue_row_with_null_user_id_tokens_fall_into_unassigned(_issue_user_id_nullable):
    _seed_issue(REPO, 615, user_id_null=True)
    _seed_issue(REPO, 616, creator="alice")
    for tid in ("t_1337_null", "t_1337_orphan"):
        _exec(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, prompt,"
            " repo_key, agent_type, issue_id, status) VALUES"
            f" ('{tid}','sess',7,'p',?,'coding','#{615 if tid == 't_1337_null' else 999}','completed')",
            (REPO,))
    lu = __import__(
        "src.domains.insight.observability.llm_usage", fromlist=["record_usage"]).record_usage
    lu("t_1337_null",
       [{"model": "glm-5.3", "input": 40, "output": 4, "turn": 0}],
       source="hermes")
    lu("t_1337_orphan",
       [{"model": "glm-5.3", "input": 60, "output": 6, "turn": 0}],
       source="hermes")
    cli, app, _dep = _client()
    try:
        body = cli.get("/api/dashboard/efficiency",
                       params={"repo": "org/repo"}).json()
        by = {c["user"]: c for c in body["contributors"]}
        assert by[UNASSIGNED]["total_tokens"] == 44, by.get(UNASSIGNED)
        assert by["alice"]["total_tokens"] == 0
        assert body["total_tokens"] == 44, body["total_tokens"]
    finally:
        app.dependency_overrides.pop(_dep, None)



def test_ensure_assignee_task_card_writes_created_by():
    from src.domains.runtime.issues_center import _ensure_assignee_task_card
    _seed_account(_UID_BASE + 4, "dave")
    task_id = _ensure_assignee_task_card(_UID_BASE + 4, "", REPO, 631,
                                         "t", "d")
    assert task_id
    row = _exec(
        "SELECT created_by FROM issue WHERE repo_key=? AND issue_number=?",
        (REPO, 631)).fetchone()
    assert row and row[0] == "dave", row


def test_ensure_issue_task_writes_created_by_from_sender():
    from src.domains.runtime.routes.tasks import ensure_issue_task
    _seed_mapping(_UID_BASE + 5, gitcode_user="erin")
    task_id = ensure_issue_task(REPO, 632, title="t", sender="erin")
    assert task_id
    row = _exec(
        "SELECT created_by FROM issue WHERE repo_key=? AND issue_number=?",
        (REPO, 632)).fetchone()
    assert row and row[0] == "erin", row


def test_sync_issue_fields_creates_row_with_created_by():
    from src.api.session_store import _sync_issue_fields
    _sync_issue_fields(REPO, "#633", {"stage": "coding"},
                       ensure_row=True, assignee="frank")
    row = _exec(
        "SELECT created_by, assignee FROM issue WHERE repo_key=?"
        " AND issue_number=?", (REPO, 633)).fetchone()
    assert row and row[0] == "frank" and row[1] == "frank", row


def test_bot_rule_keeps_human_logins_ending_with_bot():
    for num, creator in ((651, "abbot"), (652, "robot"), (653, "talbot")):
        _seed_issue(REPO, num, creator=creator)
    cli, app, _dep = _client()
    try:
        body = cli.get("/api/dashboard/efficiency",
                       params={"repo": "org/repo"}).json()
        users = sorted(c["user"] for c in body["contributors"])
        assert users == ["abbot", "robot", "talbot"], users
        assert body["total_issues"] == 3, body["total_issues"]
    finally:
        app.dependency_overrides.pop(_dep, None)
